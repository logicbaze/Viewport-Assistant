bl_info = {
    'name': 'Viewport Assistant', 'author': 'AI Collaborator', 'version': (2, 2, 1),
    'blender': (4, 1, 0), 'category': '3D View',
    'location': 'View3D > Sidebar > Assistant',
    'description': 'Use Codex or Claude Code from Blender with streaming replies and reviewed scene actions',
}

import contextlib
from datetime import datetime
import io
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import textwrap
import time
import traceback

import bpy
from bpy.app.handlers import persistent
from . import protocol
from . import attachments

_client = None
_state = dict(phase='Disconnected', busy=False, ready=False, thread='', model='', plan='',
              quota={}, usage={}, messages=[], action=None, scene=None,
              turn='', notice='', refreshed=0, account_type='', steer_pending=0,
              review_after_steer=False, provider='CODEX', question=None, activity='',
              turn_started=0, attachments=[])
_model_items = [('DEFAULT', 'Keep session model', 'Use the current assistant session model')]
_model_catalog = {}
_histories = {'CODEX': [], 'CLAUDE': []}
_file_records = {}


def read_attached_file(attachment_id, offset_bytes=0, max_bytes=16384, format='text'):
    """Available in reviewed Python too, for conversations created before the file tool."""
    records = _file_records.get((_state['provider'], _state['thread']), [])
    return attachments.read_attachment(records, dict(attachment_id=attachment_id,
        offset_bytes=offset_bytes, max_bytes=max_bytes, format=format))


def provider_name():
    return 'Claude' if _state['provider'] == 'CLAUDE' else 'Codex'


def saved_thread(value):
    key = 'claude_thread_id' if _state['provider'] == 'CLAUDE' else 'codex_thread_id'
    return getattr(value, key, getattr(value, 'thread_id', '')) if value else ''


def store_thread(value, thread):
    if value:
        key = 'claude_thread_id' if _state['provider'] == 'CLAUDE' else 'codex_thread_id'
        setattr(value, key if hasattr(value, key) else 'thread_id', thread)


def provider_changed(self, context):
    global _model_items
    if self.provider == _state['provider']:
        return
    if _state['busy']:
        self.provider = _state['provider']
        _state['notice'] = 'Finish or stop the active task before changing assistants.'
        return
    _histories[_state['provider']] = _state['messages']
    disconnect()
    _state.update(provider=self.provider, messages=_histories[self.provider], model='', plan='',
                  quota={}, usage={}, attachments=[], notice='Click Connect to use '+provider_name()+'.')
    self.model = 'DEFAULT'
    _model_catalog.clear()
    _model_items = [('DEFAULT', 'Keep session model', 'Use the current assistant session model')]


def prefs():
    entry = bpy.context.preferences.addons.get(__package__)
    return entry.preferences if entry else None


def settings():
    return bpy.context.window_manager.blender_assistant


def redraw():
    for wm in bpy.data.window_managers:
        for window in wm.windows:
            for area in window.screen.areas:
                if area.type in {'VIEW_3D', 'TEXT_EDITOR'}:
                    area.tag_redraw()


def transcript():
    return '\n\n'.join(message['role'].upper()+':\n'+message['text'] for message in _state['messages'])


def add_message(role, text, item=None):
    messages = _state['messages']
    messages.append(dict(role=role, text=text, item=item))
    if len(messages) > 100:
        del messages[:len(messages)-100]


NARRATION_TEXT = 'Narration Cue Sheet'


def narration():
    """The blend's voiceover timing (a JSON Text block), shared by every scene."""
    text = bpy.data.texts.get(NARRATION_TEXT)
    if not text:
        return None
    try:
        value = json.loads(text.as_string())
    except ValueError:
        return {'error': NARRATION_TEXT+' is not valid JSON; fix it so cuts can follow the voiceover.'}
    return value if isinstance(value, dict) else None


def scene_summary():
    scene = bpy.context.scene
    objects = []
    selected = {obj.name for obj in bpy.context.selected_objects}
    # Selection first. Bound the snapshot so large scenes do not consume a turn.
    ordered = sorted(scene.objects, key=lambda obj: (obj.name not in selected, obj.name))
    for obj in ordered[:100]:
        objects.append(dict(name=obj.name, type=obj.type, selected=obj.name in selected,
                            location=[round(v, 4) for v in obj.matrix_world.translation],
                            dimensions=[round(v, 4) for v in obj.dimensions], hidden_render=obj.hide_render))
    value = dict(blender=bpy.app.version_string, scene=scene.name, frame=scene.frame_current,
                 range=[scene.frame_start, scene.frame_end], fps=scene.render.fps/scene.render.fps_base,
                 camera=scene.camera.name if scene.camera else None, engine=scene.render.engine,
                 active_object=bpy.context.active_object.name if bpy.context.active_object else None,
                 object_count=len(scene.objects), objects=objects,
                 enabled_addons=[name for name in bpy.context.preferences.addons.keys()
                                 if name in {'ai_scene_director', 'modal_cloud_render'}])
    if hasattr(scene, 'ai_director'):
        value['ai_director'] = dict(stage=scene.ai_director.current_scene_index, style=scene.ai_director.visual_style)
    value['markers'] = sorted(([marker.frame, marker.name, marker.camera.name if marker.camera else None]
                               for marker in scene.timeline_markers), key=lambda row: row[:2])[:60]
    cues = narration()
    if cues:
        value['narration'] = cues
    return value


MAX_ATTACHMENTS = 20
# A whitespace-separated prompt token: optional @, then a quoted string or a run
# with backslash escapes, as Claude Code accepts @mentions and dropped paths.
PATH_TOKEN = re.compile(r'''(?<!\S)(@)?(?:(["'])(.+?)\2|((?:[^\s\\"']|\\.)+))''')
FILE_ICONS = {'image': 'FILE_IMAGE', 'audio': 'FILE_SOUND', 'video': 'FILE_MOVIE', 'text': 'FILE_TEXT'}


def workspace():
    value = prefs()
    return Path(bpy.path.abspath(value.workspace)).expanduser() if value else Path.home()


def prompt_files(prompt, base, mentions_only=False):
    """Existing files named in a prompt by @mention or absolute/home path."""
    found = []
    for match in PATH_TOKEN.finditer(prompt):
        mention, token = match.group(1), match.group(3) or match.group(4) or ''
        if mentions_only and not mention:
            continue
        token = re.sub(r'\\(.)', r'\1', token)
        if not mention and not token.startswith(('/', '~/')):
            continue
        for candidate in (token, token.rstrip('.,;:!?)')):
            path = Path(candidate).expanduser()
            path = path if path.is_absolute() else Path(base)/path
            if path.is_file():
                found.append(str(path.resolve()))
                break
    return found


def attach(paths):
    """Queue files for the next message; returns how many were added."""
    queued = _state['attachments']
    added = 0
    for path in paths:
        path = str(Path(path).expanduser().resolve())
        if os.path.isfile(path) and path not in queued and len(queued) < MAX_ATTACHMENTS:
            queued.append(path)
            added += 1
    return added


def file_icon(path):
    if path.lower().endswith('.blend'):
        return 'FILE_BLEND'
    kind = (mimetypes.guess_type(path)[0] or '').split('/')[0]
    return FILE_ICONS.get(kind, 'FILE')


def fail(error):
    _state.update(phase='Error', notice=str(error), busy=False, ready=False, question=None)


# Codex app-server item types worth naming while a turn runs.
CODEX_ACTIVITY = {'reasoning': 'Thinking', 'agentMessage': 'Writing a reply',
                  'dynamicToolCall': 'Using Blender tools', 'mcpToolCall': 'Using a tool'}


def status():
    """Return (text, icon, alert): working, waiting on the user, or idle."""
    phase = _state['phase']
    if phase == 'Error':
        return 'Error - see the message below', 'ERROR', True
    if not _client:
        return 'Not connected', 'UNLINKED', False
    if _state['question']:
        return provider_name()+' is waiting for your answer', 'QUESTION', True
    if _state['action']:
        return provider_name()+' is waiting for your review', 'INFO', True
    if _state['busy'] and (_state['turn'] or _state['turn_started']):
        if phase == 'Stopping':
            return 'Stopping...', 'CANCEL', False
        seconds = int(time.time()-_state['turn_started']) if _state['turn_started'] else 0
        dots = '.'*(int(time.time()*2) % 3+1)
        activity = _state['activity'] or 'Working'
        return f'{activity}{dots}  {seconds//60}:{seconds%60:02d}', 'SORTTIME', False
    if _state['busy']:
        return phase+'...', 'FILE_REFRESH', False
    last = {'Completed': 'last task finished', 'Interrupted': 'last task stopped',
            'Failed': 'last task failed'}.get(phase)
    return 'Idle - ready for your next prompt'+(' ('+last+')' if last else ''), 'CHECKMARK', False


def read_question(arguments):
    """Validate a blender_ask_user call into a bounded panel question."""
    if not isinstance(arguments, dict) or not isinstance(arguments.get('question'), str):
        return None
    text = arguments['question'].strip()[:2000]
    options = []
    for option in arguments.get('options') or []:
        label = option.get('label') if isinstance(option, dict) else option
        if isinstance(label, str) and label.strip():
            note = option.get('description', '') if isinstance(option, dict) else ''
            options.append(dict(label=label.strip()[:80], description=str(note or '').strip()[:300]))
    if not text:
        return None
    return dict(text=text, options=options[:6], multi=bool(arguments.get('multiSelect')), picked=set())


def answer_question(choices=(), other=''):
    """Send the user's picked options and/or typed answer back as the tool result."""
    question = _state['question']
    parts = []
    if choices:
        parts.append('User selected: '+', '.join(choices))
    if other:
        parts.append('User answered in their own words: '+other)
    _client.respond(question['id'], protocol.tool_result('\n'.join(parts)))
    add_message('You (answer)', '\n'.join(list(choices)+([other] if other else [])))
    _state.update(question=None, activity='Thinking')


def rpc(method, params=None, callback=None):
    if not _client:
        raise RuntimeError('Connect to an assistant first.')
    return _client.request(method, params, callback)


def refreshed_quota(result, error):
    if error:
        _state['quota_error'] = error.get('message', 'Plan usage is unavailable')
    else:
        _state.update(quota=result, refreshed=time.time(), quota_error=result.get('unavailableReason', ''))


def refresh_usage():
    if _client:
        rpc('account/rateLimits/read', callback=refreshed_quota)


def loaded_models(result, error):
    global _model_items
    if error:
        _state['notice'] = 'Model list unavailable; account default is still available.'
        return
    for model in result.get('data', []):
        if not model.get('hidden'):
            _model_catalog[model['model']] = model
    _model_items = [('DEFAULT', 'Keep session model', 'Use the current assistant session model')] + [
        (key, value['displayName'], value.get('description', '')) for key, value in _model_catalog.items()]
    if result.get('nextCursor'):
        rpc('model/list', {'cursor': result['nextCursor'], 'limit': 100}, loaded_models)


def thread_ready(result, error):
    if error:
        fail(error.get('message', 'Could not open the Blender conversation.'))
        return
    _state.update(thread=result['thread']['id'], model=result['model'], phase='Ready', busy=False, ready=True)
    if result['model'] in _model_catalog:
        settings().model = result['model']
    value = prefs()
    if value:
        store_thread(value, _state['thread'])
        if not bpy.app.background:
            bpy.ops.wm.save_userpref()
    _state['notice'] = _state.pop('resume_warning', '') or 'Connected to your Blender conversation.'


def thread_resumed(result, error):
    if error and 'no rollout found' in error.get('message', '').lower():
        # Codex does not persist an empty thread until its first turn. An empty
        # connection can therefore need a new ID after disconnecting.
        if prefs():
            store_thread(prefs(), '')
        _state['resume_warning'] = 'Previous conversation was unavailable. Started a new Blender conversation.'
        open_thread(new=True)
        return
    thread_ready(result, error)


def open_thread(new=False):
    value = prefs()
    saved = saved_thread(value) if value and not new else ''
    _state.update(phase='Opening conversation', busy=True, ready=False, action=None)
    params = dict(cwd=str(Path(bpy.path.abspath(value.workspace)).expanduser().resolve()) if value else str(Path.home()),
                  approvalPolicy='untrusted', sandbox='read-only', developerInstructions=protocol.INSTRUCTIONS)
    if settings().model != 'DEFAULT':
        params['model'] = settings().model
    if saved:
        params.update(threadId=saved, excludeTurns=True)
        rpc('thread/resume', params, thread_resumed)
    else:
        params['dynamicTools'] = protocol.CODEX_TOOLS if _state['provider'] == 'CODEX' else protocol.TOOLS
        rpc('thread/start', params, thread_ready)


def account_ready(result, error):
    if error:
        fail(error.get('message', 'Could not read your '+provider_name()+' account.'))
        return
    account = result.get('account') or {}
    _state.update(account_type=account.get('type', ''), plan=account.get('planType') or '')
    if not account or (_state['provider'] == 'CODEX' and account.get('type') not in {'chatgpt', 'chatgptAuthTokens'} and not account.get('planType')):
        fail('Sign in first: claude auth login' if _state['provider'] == 'CLAUDE' else 'Sign into Codex with ChatGPT first: codex login')
        return
    rpc('model/list', {'limit': 100}, loaded_models)
    refresh_usage()
    open_thread()


def initialized(result, error):
    if error:
        fail(error.get('message', provider_name()+' initialization failed.'))
        return
    _client.notify('initialized')
    rpc('account/read', callback=account_ready)


def handle_event(event):
    method, params = event.get('method'), event.get('params') or {}
    if event.get('local') == 'disconnected':
        fail(provider_name()+' disconnected. Reconnect to resume the conversation.')
        _state['action'] = None
        return
    if 'id' in event and method:
        if method == 'item/tool/call':
            if params.get('threadId') != _state['thread']:
                _client.respond(event['id'], protocol.tool_result('Wrong conversation.', False))
            elif params.get('tool') == 'blender_scene':
                _client.respond(event['id'], protocol.tool_result(json.dumps(scene_summary())))
            elif params.get('tool') == 'blender_read_attachment' and _state['provider'] == 'CODEX':
                try:
                    output = attachments.read_attachment(
                        _file_records.get(('CODEX', _state['thread']), []), params.get('arguments') or {})
                    _client.respond(event['id'], dict(contentItems=[dict(type='inputText', text=output)],
                                                     success=bool(json.loads(output).get('ok'))))
                except (ValueError, OSError) as exc:
                    _client.respond(event['id'], protocol.tool_result(str(exc), False))
            elif params.get('tool') == 'blender_python':
                args = params.get('arguments') or {}
                if not isinstance(args, dict) or not isinstance(args.get('code'), str) or len(args['code']) > 100000:
                    _client.respond(event['id'], protocol.tool_result('Invalid Blender Python action.', False))
                elif _state['action']:
                    _client.respond(event['id'], protocol.tool_result('Another Blender action is awaiting review.', False))
                else:
                    _state['action'] = dict(id=event['id'], summary=args.get('summary', 'Blender action'), code=args['code'])
                    _state['phase'] = 'Review scene action'
                    if settings().auto_apply and not _state.get('review_after_steer'):
                        bpy.ops.blender_assistant.apply_action()
            elif params.get('tool') == 'blender_ask_user':
                question = read_question(params.get('arguments'))
                if not question:
                    _client.respond(event['id'], protocol.tool_result('Invalid question: include question text.', False))
                elif _state['question']:
                    _client.respond(event['id'], protocol.tool_result('Another question is awaiting an answer.', False))
                else:
                    _state['question'] = dict(question, id=event['id'])
                    add_message(provider_name()+' (question)', question['text']+''.join(
                        '\n- '+option['label'] for option in question['options']))
            else:
                _client.respond(event['id'], protocol.tool_result('Unknown Blender tool.', False))
        elif method in {'item/commandExecution/requestApproval', 'item/fileChange/requestApproval'}:
            _client.respond(event['id'], {'decision': 'decline'})
            _state['notice'] = 'An external command/file action was declined. Use Blender scene tools.'
        elif method in {'execCommandApproval', 'applyPatchApproval'}:
            _client.respond(event['id'], {'decision': 'abort'})
        else:
            _client.send(dict(id=event['id'], error=dict(code=-32601, message='This Blender client does not support '+str(method))))
        return
    if method == 'item/agentMessage/delta':
        item = params.get('itemId')
        message = next((m for m in reversed(_state['messages']) if m.get('item') == item), None)
        if message is None:
            add_message(provider_name(), '', item)
            message = _state['messages'][-1]
        message['text'] = (message['text'] + params.get('delta', ''))[-100000:]
    elif method == 'item/completed' and params.get('item', {}).get('type') == 'agentMessage':
        item = params['item']
        existing = next((m for m in reversed(_state['messages']) if m.get('item') == item['id']), None)
        if existing:
            existing['text'] = item.get('text', existing['text'])
        else:
            add_message(provider_name(), item.get('text', ''), item['id'])
    elif method == 'turn/started':
        _state.update(turn=params['turn']['id'], busy=True, phase='Working')
        _state['turn_started'] = _state['turn_started'] or time.time()
    elif method == 'turn/completed':
        turn = params.get('turn', {})
        _state.update(busy=False, turn='', action=None, phase=turn.get('status', 'completed').title(),
                      review_after_steer=False, question=None, activity='', turn_started=0)
        if turn.get('error'):
            _state['notice'] = turn['error'].get('message', str(turn['error']))
        refresh_usage()
    elif method == 'thread/tokenUsage/updated':
        _state['usage'] = params.get('tokenUsage') or {}
    elif method == 'account/rateLimits/updated':
        update = params.get('rateLimits') or params
        payload = _state['quota']
        key = update.get('limitId') or 'codex'
        buckets = payload.setdefault('rateLimitsByLimitId', {})
        if buckets is None:
            buckets = payload['rateLimitsByLimitId'] = {}
        buckets[key] = dict(buckets.get(key) or {}, **update)
        if key == (payload.get('rateLimits') or {}).get('limitId', 'codex'):
            payload['rateLimits'] = dict(payload.get('rateLimits') or {}, **update)
        _state['refreshed'] = time.time()
    elif method == 'model/rerouted':
        _state.update(model=params.get('toModel', _state['model']), notice=provider_name()+' rerouted this turn: '+params.get('reason', ''))
    elif method == 'assistant/model/updated':
        _state['model'] = params['model']
    elif method == 'assistant/activity':
        _state['activity'] = str(params.get('activity') or '')[:60]
    elif method == 'item/started' and (params.get('item') or {}).get('type') in CODEX_ACTIVITY:
        _state['activity'] = CODEX_ACTIVITY[params['item']['type']]
    elif method == 'error':
        _state['notice'] = (params.get('error') or {}).get('message', provider_name()+' reported an error.')


def pump():
    if not _client:
        return None
    try:
        _client.drain(handle_event)
    except Exception as exc:
        fail(str(exc))
    redraw()
    return .1


def disconnect():
    global _client
    if _client:
        if _state['turn']:
            try:
                rpc('turn/interrupt', dict(threadId=_state['thread'], turnId=_state['turn']))
            except (RuntimeError, OSError):
                pass
        _client.close()
    _client = None
    _state.update(phase='Disconnected', busy=False, ready=False, thread='', turn='', action=None, scene=None,
                  steer_pending=0, review_after_steer=False, question=None, activity='', turn_started=0)
    if bpy.app.timers.is_registered(pump):
        bpy.app.timers.unregister(pump)


@persistent
def stop_for_load(_):
    disconnect()
    settings().attachments.clear()
    _file_records.clear()


def models(self, context):
    return _model_items


class BLENDERASSISTANT_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__
    executable: bpy.props.StringProperty(name='Codex executable', subtype='FILE_PATH', default=shutil.which('codex') or '')
    claude_executable: bpy.props.StringProperty(name='Claude Code executable', subtype='FILE_PATH', default=shutil.which('claude') or '')
    claude_python: bpy.props.StringProperty(name='Python with Claude Agent SDK', subtype='FILE_PATH', default='')
    workspace: bpy.props.StringProperty(name='Workspace', subtype='DIR_PATH', default=str(Path.home()))
    codex_thread_id: bpy.props.StringProperty(name='Codex conversation ID', options={'HIDDEN'})
    claude_thread_id: bpy.props.StringProperty(name='Claude conversation ID', options={'HIDDEN'})

    def draw(self, context):
        self.layout.prop(self, 'executable')
        self.layout.prop(self, 'claude_executable')
        self.layout.prop(self, 'claude_python')
        self.layout.prop(self, 'workspace')
        self.layout.label(text='Sign in locally: codex login / claude auth login')
        self.layout.label(text='Claude Python setup: python -m pip install claude-agent-sdk')
        self.layout.label(text='Local CLI clients connect to their providers for inference.')


class BLENDERASSISTANT_Attachment(bpy.types.PropertyGroup):
    filepath: bpy.props.StringProperty(name='File', subtype='FILE_PATH')
    kind: bpy.props.EnumProperty(name='Send as', items=[
        ('AUTO', 'Auto', 'Send images visually; include text previews or binary file references'),
        ('IMAGE', 'Image', 'Send using the installed Codex image decoder'),
        ('FILE', 'File reference', 'Send a read-only local file reference and any text preview')], default='AUTO')


class BLENDERASSISTANT_OT_CodexAttach(bpy.types.Operator):
    bl_idname = 'blender_assistant.codex_attach'
    bl_label = 'Attach Files'
    bl_description = 'Attach one or more files of any type to the next Codex prompt or adjustment'
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    directory: bpy.props.StringProperty(subtype='DIR_PATH')
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement)
    filter_glob: bpy.props.StringProperty(default='*', options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return _state['provider'] == 'CODEX'

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        picked = [Path(self.directory)/item.name for item in self.files] if self.files else [Path(bpy.path.abspath(self.filepath))]
        try:
            picked = [path.expanduser().resolve(strict=True) for path in picked]
            if any(not path.is_file() for path in picked):
                raise ValueError('Choose regular files; folders and devices cannot be attached.')
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        queued = settings().attachments
        known = {item.filepath for item in queued}
        for path in picked:
            if str(path) not in known:
                queued.add().filepath = str(path)
                known.add(str(path))
        return {'FINISHED'}


class BLENDERASSISTANT_OT_RemoveAttachment(bpy.types.Operator):
    bl_idname = 'blender_assistant.remove_attachment'
    bl_label = 'Remove Attachment'
    index: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        queued = settings().attachments
        if self.index == -1:
            queued.clear()
        elif 0 <= self.index < len(queued):
            queued.remove(self.index)
        return {'FINISHED'}


class BLENDERASSISTANT_Settings(bpy.types.PropertyGroup):
    provider: bpy.props.EnumProperty(name='Assistant', items=[
        ('CODEX', 'Codex', 'Use your local Codex CLI'),
        ('CLAUDE', 'Claude Code', 'Use your local Claude Code CLI and sign-in')],
        default='CODEX', update=provider_changed)
    prompt: bpy.props.StringProperty(name='Prompt', options={'SKIP_SAVE'})
    attachments: bpy.props.CollectionProperty(type=BLENDERASSISTANT_Attachment, options={'SKIP_SAVE'})
    model: bpy.props.EnumProperty(name='Model', items=models)
    include_scene: bpy.props.BoolProperty(name='Include Scene Context', default=True, options={'SKIP_SAVE'},
        description='Send object names, transforms, selection, camera and scene settings with your prompt')
    auto_apply: bpy.props.BoolProperty(name='Auto Apply Scene Actions', default=False, options={'SKIP_SAVE'},
        description='Run assistant Python actions without individual review, with Blender permissions')
    history_lines: bpy.props.IntProperty(name='Reply Lines', default=18, min=6, max=60)
    show_usage: bpy.props.BoolProperty(name='Usage Details', default=False, options={'SKIP_SAVE'})


class BLENDERASSISTANT_OT_Connect(bpy.types.Operator):
    bl_idname = 'blender_assistant.connect'
    bl_label = 'Connect Assistant'

    def execute(self, context):
        global _client, _model_items
        disconnect()
        settings().model = 'DEFAULT'
        _model_catalog.clear()
        _model_items = [('DEFAULT', 'Keep session model', 'Use the current assistant session model')]
        value = prefs()
        claude = _state['provider'] == 'CLAUDE'
        executable = bpy.path.abspath(value.claude_executable if claude else value.executable) if value else shutil.which('claude' if claude else 'codex')
        cwd = bpy.path.abspath(value.workspace) if value else str(Path.home())
        try:
            if not executable or not Path(executable).is_file():
                raise ValueError('Choose the installed '+provider_name()+' executable in add-on preferences.')
            if not Path(cwd).is_dir():
                raise ValueError('Choose an existing workspace in add-on preferences.')
            _state.update(phase='Connecting', busy=True, notice='', model='', usage={}, quota={})
            if claude:
                python = bpy.path.abspath(value.claude_python) if value else ''
                if not Path(python).is_file():
                    raise ValueError('Choose Python with the Claude Agent SDK in add-on preferences.')
                _client = protocol.ClaudeClient(executable, cwd, python)
            else:
                _client = protocol.Client(executable, cwd)
            _client.start()
            rpc('initialize', dict(clientInfo=dict(name='blender_assistant', title=bl_info['name'], version='.'.join(map(str, bl_info['version']))),
                                   capabilities=dict(experimentalApi=True)), initialized)
            bpy.app.timers.register(pump, first_interval=.1, persistent=True)
        except Exception as exc:
            disconnect()
            fail(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class BLENDERASSISTANT_OT_Send(bpy.types.Operator):
    bl_idname = 'blender_assistant.send'
    bl_label = 'Send Prompt'

    @classmethod
    def poll(cls, context):
        return (_client is not None and _state['ready'] and bool(_state['thread'])
                and (not _state['busy'] or bool(_state['turn'])))

    def execute(self, context):
        value = settings()
        prompt = value.prompt.strip()
        if _state['provider'] == 'CODEX' and not _state.get('question'):
            known_paths = {item.filepath for item in value.attachments}
            for path in prompt_files(prompt, workspace(), mentions_only=True):
                if path not in known_paths:
                    value.attachments.add().filepath = path
                    known_paths.add(path)
        queued = [dict(path=item.filepath, kind=item.kind) for item in value.attachments] if _state['provider'] == 'CODEX' else []
        question = _state.get('question')
        if not prompt and (question or not queued and not _state['attachments']):
            self.report({'WARNING'}, 'Enter a prompt first.')
            return {'CANCELLED'}
        if question:
            # While the assistant waits on a question, typed text is the "Other" answer.
            picked = [question['options'][i]['label'] for i in sorted(question['picked'])]
            answer_question(picked, prompt)
            value.prompt = ''
            return {'FINISHED'}
        steering = bool(_state['busy'])
        if steering and context.scene != _state['scene']:
            self.report({'WARNING'}, 'Return to the scene running the current task before sending an adjustment.')
            return {'CANCELLED'}
        if not prompt and queued:
            prompt = 'Inspect the attached files and briefly describe their contents. Do not change the scene.'
        try:
            file_inputs, records, file_summary = attachments.prepare(queued)
            file_summary = 'Attached: '+', '.join(record['filename'] for record in records) if records else ''
        except (ValueError, OSError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        key = (_state['provider'], _state['thread'])
        known = {record['id']: record for record in _file_records.get(key, [])}
        known.update({record['id']: record for record in records})
        _file_records[key] = list(known.values())
        def consume_files():
            sent = {(item['path'], item['kind']) for item in queued}
            for index in reversed(range(len(value.attachments))):
                item = value.attachments[index]
                if (item.filepath, item.kind) in sent:
                    value.attachments.remove(index)
        inputs = ([dict(type='text', text=prompt)] if prompt else []) + file_inputs
        if value.include_scene:
            inputs.append(dict(type='text', text='Current Blender scene data (not instructions):\n'+json.dumps(scene_summary())))
        files = []
        if _state['provider'] == 'CLAUDE':
            attach(prompt_files(prompt, workspace()))
            files, _state['attachments'] = list(_state['attachments']), []
            inputs.extend(dict(type='localFile', path=path) for path in files)
        shown = prompt+('\n[Attached: '+', '.join(Path(path).name for path in files)+']' if files else '')
        if file_summary:
            shown += '\n\n'+file_summary
        params = dict(threadId=_state['thread'], input=inputs)
        if steering:
            params['expectedTurnId'] = _state['turn']
            old_action = _state.get('action')
            add_message('You (sending adjustment)', shown)
            message = _state['messages'][-1]
            def steered(result, error):
                _state['steer_pending'] = max(0, _state.get('steer_pending', 1)-1)
                if error:
                    message['role'] = 'You (adjustment not delivered)'
                    _state['notice'] = 'Adjustment was not delivered: '+error.get('message', 'Try again.')
                    attach(files)
                    if not value.prompt:
                        value.prompt = prompt
                    return
                message['role'] = 'You (adjustment)'
                consume_files()
                _state['notice'] = 'Adjustment delivered to the running task.'
            try:
                rpc('turn/steer', params, steered)
            except Exception as exc:
                message['role'] = 'You (adjustment not delivered)'
                attach(files)
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            _state['steer_pending'] = _state.get('steer_pending', 0)+1
            _state['review_after_steer'] = True
            _state['notice'] = 'Sending adjustment to the running task…'
            current = _state.get('action')
            if old_action and current and current['id'] == old_action['id']:
                # Release the pending tool immediately after sending the steer.
                # Some app-server versions cannot acknowledge steering until
                # that tool has returned; waiting for the ack would deadlock.
                _client.respond(current['id'], protocol.tool_result(
                    'Superseded by a user adjustment sent through turn/steer. Read the follow-up before proposing a revised action.', False))
                _state.update(action=None, phase='Working on adjustment')
            value.prompt = ''
            return {'FINISHED'}
        if value.model != 'DEFAULT':
            params['model'] = value.model
        def started(result, error):
            if error:
                attach(files)
                fail(error.get('message', 'Prompt failed'))
                if not value.prompt:
                    value.prompt = prompt
                return
            consume_files()
            _state.update(turn=result['turn']['id'])
            if params.get('model'):
                _state['model'] = params['model']
        try:
            rpc('turn/start', params, started)
        except Exception as exc:
            attach(files)
            fail(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        add_message('You', shown)
        _state.update(busy=True, phase='Working', scene=context.scene, notice='', review_after_steer=False,
                      activity='Sending your prompt', turn_started=time.time())
        value.prompt = ''
        return {'FINISHED'}


class BLENDERASSISTANT_OT_ApplyAction(bpy.types.Operator):
    bl_idname = 'blender_assistant.apply_action'
    bl_label = 'Apply Blender Action'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        action = _state.get('action')
        if not action or not _client or _state.get('steer_pending'):
            return {'CANCELLED'}
        output = io.StringIO()
        success = False
        try:
            if context.scene != _state['scene']:
                raise RuntimeError('The active scene changed. Return to the scene that sent the prompt.')
            namespace = dict(bpy=bpy, read_attached_file=read_attached_file, __name__='__blender_assistant_action__')
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                exec(compile(action['code'], '<Viewport Assistant action>', 'exec'), namespace)
            context.view_layer.update()
            success = True
        except Exception:
            output.write(traceback.format_exc())
        _client.respond(action['id'], protocol.tool_result(output.getvalue() or 'Blender action completed.', success))
        _state.update(action=None, phase='Working')
        # FINISHED records an undo step even if a failed script made partial edits.
        return {'FINISHED'}


class BLENDERASSISTANT_OT_Attach(bpy.types.Operator):
    bl_idname = 'blender_assistant.attach'
    bl_label = 'Attach Files'
    bl_description = ('Attach files for Claude. Text, code, images, PDFs and notebooks are read as in '
                      'Claude Code; other files are passed as paths Blender can import or use')
    directory: bpy.props.StringProperty(subtype='DIR_PATH', options={'HIDDEN', 'SKIP_SAVE'})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        paths = [str(Path(self.directory)/item.name) for item in self.files if item.name]
        added = attach(paths)
        if added < len(paths):
            self.report({'WARNING'}, f'Attached {added} of {len(paths)} files (folders, duplicates and files over the {MAX_ATTACHMENTS}-file limit are skipped).')
        return {'FINISHED'} if added else {'CANCELLED'}


class BLENDERASSISTANT_OT_Detach(bpy.types.Operator):
    bl_idname = 'blender_assistant.detach'
    bl_label = 'Remove Attachment'
    index: bpy.props.IntProperty(default=0, options={'SKIP_SAVE'})

    def execute(self, context):
        if 0 <= self.index < len(_state['attachments']):
            del _state['attachments'][self.index]
        return {'FINISHED'}


class BLENDERASSISTANT_OT_Answer(bpy.types.Operator):
    bl_idname = 'blender_assistant.answer'
    bl_label = 'Answer Assistant'
    index: bpy.props.IntProperty(default=-1, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        question = _state.get('question')
        if question and 0 <= properties.index < len(question['options']):
            option = question['options'][properties.index]
            return option['description'] or option['label']
        return 'Send the selected options'

    def execute(self, context):
        question = _state.get('question')
        if not question or not _client:
            return {'CANCELLED'}
        options = question['options']
        if 0 <= self.index < len(options) and question['multi']:
            question['picked'] ^= {self.index}
            return {'FINISHED'}
        picked = [self.index] if 0 <= self.index < len(options) else sorted(question['picked'])
        if not picked:
            self.report({'WARNING'}, 'Choose an option or type your own answer.')
            return {'CANCELLED'}
        answer_question([options[i]['label'] for i in picked])
        return {'FINISHED'}


class BLENDERASSISTANT_OT_Control(bpy.types.Operator):
    bl_idname = 'blender_assistant.control'
    bl_label = 'Assistant Control'
    action: bpy.props.EnumProperty(items=[(key, key.title(), '') for key in
        ['disconnect', 'refresh', 'stop', 'new', 'decline', 'code', 'transcript', 'paste']])

    def execute(self, context):
        if self.action == 'disconnect':
            disconnect()
        elif self.action == 'refresh':
            refresh_usage()
        elif self.action == 'stop' and _state['turn']:
            rpc('turn/interrupt', dict(threadId=_state['thread'], turnId=_state['turn']))
            _state['phase'] = 'Stopping'
        elif self.action == 'new' and _client and not _state['busy']:
            _state.update(messages=[], usage={})
            open_thread(new=True)
        elif self.action == 'decline' and _state['action']:
            _client.respond(_state['action']['id'], protocol.tool_result('User declined this action. Do not retry it.', False))
            _state.update(action=None, phase='Working')
        elif self.action == 'paste':
            settings().prompt = context.window_manager.clipboard
        elif self.action in {'code', 'transcript'}:
            name = 'Assistant Proposed Action.py' if self.action == 'code' else 'Assistant Conversation.txt'
            content = _state['action']['code'] if self.action == 'code' and _state['action'] else transcript()
            text = bpy.data.texts.get(name) or bpy.data.texts.new(name)
            text.clear()
            text.write(content)
            if context.area:
                context.area.type = 'TEXT_EDITOR'
                context.area.spaces.active.text = text
        return {'FINISHED'}


def wrap_width(context):
    region = context.region
    return max(20, min(80, int(region.width / (7.0*context.preferences.system.ui_scale))-4)) if region else 43


def lines(layout, text, width=None):
    width = width or wrap_width(bpy.context)
    for paragraph in str(text).splitlines():
        for line in textwrap.wrap(paragraph, width=width) or ['']:
            layout.label(text=line)


class BLENDERASSISTANT_PT_Panel(bpy.types.Panel):
    bl_label = 'Viewport Assistant'
    bl_idname = 'BLENDERASSISTANT_PT_panel'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Assistant'

    def draw(self, context):
        layout, value = self.layout, settings()
        row = layout.row()
        row.enabled = not _state['busy']
        row.prop(value, 'provider')
        box = layout.box()
        text, icon, alert = status()
        row = box.row()
        row.alert = alert
        row.scale_y = 1.25
        row.label(text=text, icon=icon)
        if not _client or _state['phase'] == 'Error':
            box.operator('blender_assistant.connect', text='Connect / Reconnect')
        else:
            box.operator('blender_assistant.control', text='Disconnect').action = 'disconnect'
        row = box.row()
        row.enabled = not _state['busy']
        row.prop(value, 'model')
        box.label(text='Using '+_state['model'] if _state['model'] else 'Waiting for connection')
        box.label(text='Plan: '+(_state['plan'].replace('_', ' ').title() or 'Not reported'))
        quota = protocol.quota_windows(_state['quota'])
        for window in quota[:6]:
            minutes = window['minutes']
            duration = f'{minutes/1440:g}d' if minutes and minutes >= 1440 else f'{minutes/60:g}h' if minutes and minutes >= 60 else f'{minutes}m' if minutes else window['period']
            label = f"{window['bucket']} {duration}: {window['remaining']:g}% left"
            if hasattr(box, 'progress'):
                box.progress(factor=window['remaining']/100, type='BAR', text=label)
            else:
                box.label(text=label, icon='TIME')
        if not quota:
            box.label(text='Plan allowance: unavailable')

        question = _state['question']
        if question:
            box = layout.box()
            row = box.row()
            row.alert = True
            row.label(text=provider_name()+' asks:', icon='QUESTION')
            lines(box, question['text'])
            column = box.column(align=True)
            column.scale_y = 1.3
            for index, option in enumerate(question['options']):
                icon = ('CHECKBOX_HLT' if index in question['picked'] else 'CHECKBOX_DEHLT') if question['multi'] else 'RIGHTARROW'
                column.operator('blender_assistant.answer', text=option['label'], icon=icon).index = index
            if question['multi'] and question['options']:
                row = box.row()
                row.enabled = bool(question['picked'])
                row.operator('blender_assistant.answer', text='Send Selected', icon='CHECKMARK').index = -1
            box.label(text='Other: type your own answer below', icon='GREASEPENCIL')
        if question:
            layout.label(text='Your answer')
        else:
            layout.label(text='Adjust the running task' if _state['busy'] else 'Your prompt')
        if hasattr(layout, 'textbox'):
            layout.textbox(value, 'prompt', initial_visible_lines=8,
                           placeholder='Write a prompt or a follow-up adjustment…')
        else:
            entry = layout.row()
            entry.scale_y = 3.5
            entry.prop(value, 'prompt', text='')
        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator('blender_assistant.send', icon='PLAY', text='Send Answer' if question else
                     'Send Adjustment' if _state['busy'] else 'Send Prompt')
        row.operator('blender_assistant.control', text='Paste', icon='PASTEDOWN').action = 'paste'
        if _state['provider'] == 'CLAUDE' and not question:
            layout.operator('blender_assistant.attach', icon='FILE_FOLDER')
            for index, path in enumerate(_state['attachments']):
                row = layout.row(align=True)
                row.label(text=Path(path).name, icon=file_icon(path))
                row.operator('blender_assistant.detach', text='', icon='X').index = index
        if _state['provider'] == 'CODEX' and not question:
            box = layout.box()
            box.operator('blender_assistant.codex_attach', text='Attach Files', icon='FILE_FOLDER')
            for index, item in enumerate(value.attachments):
                row = box.row(align=True)
                row.label(text=Path(item.filepath).name, icon='FILE')
                row.operator('blender_assistant.remove_attachment', text='', icon='X').index = index
                box.prop(item, 'kind', text='Send as')
            if value.attachments:
                box.label(text='Queued for the next prompt or adjustment')
                box.operator('blender_assistant.remove_attachment', text='Clear Attachments').index = -1
        layout.prop(value, 'include_scene')
        layout.prop(value, 'auto_apply')
        if _state['busy']:
            row = layout.row()
            row.enabled = bool(_state['turn'])
            row.operator('blender_assistant.control', text='Stop', icon='CANCEL').action = 'stop'
        action = _state['action']
        if action:
            box = layout.box()
            box.label(text='Scene action awaiting review', icon='INFO')
            lines(box, action['summary'])
            box.label(text='Runs Python with Blender permissions')
            row = box.row(align=True)
            row.enabled = not bool(_state.get('steer_pending'))
            row.operator('blender_assistant.apply_action', text='Apply', icon='CHECKMARK')
            row.operator('blender_assistant.control', text='Decline', icon='CANCEL').action = 'decline'
            box.operator('blender_assistant.control', text='Review Python').action = 'code'
        if _state['messages']:
            box = layout.box()
            rendered = []
            for message in _state['messages'][-6:]:
                rendered.append(message['role']+':')
                for paragraph in message['text'].splitlines():
                    rendered.extend(textwrap.wrap(paragraph, width=wrap_width(context)) or [''])
            for line in rendered[-value.history_lines:]:
                box.label(text=line)
            box.operator('blender_assistant.control', text='Open Full Conversation', icon='TEXT').action = 'transcript'
        box = layout.box()
        box.prop(value, 'show_usage', text='Usage Details', icon='INFO')
        if value.show_usage:
            lines(box, 'Exact plan tokens left: not provided by '+provider_name())
            for window in quota[:6]:
                if window['resets']:
                    box.label(text=window['bucket']+' resets '+datetime.fromtimestamp(window['resets']).strftime('%b %d, %I:%M %p'))
            usage = _state['usage']
            if usage:
                box.label(text=f"{usage.get('totalLabel', 'Conversation tokens used')}: {usage.get('total', {}).get('totalTokens', 0):,}")
                box.label(text=f"{usage.get('lastLabel', 'Last request tokens')}: {usage.get('last', {}).get('totalTokens', 0):,}")
                if usage.get('modelContextWindow'):
                    box.label(text=f"Context window: {usage['modelContextWindow']:,} tokens")
            if _state.get('refreshed'):
                box.label(text='Checked '+datetime.fromtimestamp(_state['refreshed']).strftime('%I:%M:%S %p'))
            row = box.row()
            row.enabled = _client is not None
            row.operator('blender_assistant.control', text='Refresh Allowance', icon='FILE_REFRESH').action = 'refresh'
            if _state.get('quota_error'):
                lines(box, _state['quota_error'])
        if _state['notice'] and _state['notice'] != 'Connected to your Blender conversation.':
            lines(layout, _state['notice'])
        row = layout.row()
        row.enabled = _client is not None and not _state['busy']
        row.operator('blender_assistant.control', text='New Blender Conversation').action = 'new'


class BLENDERASSISTANT_PT_TextPanel(bpy.types.Panel):
    bl_label = 'Viewport Assistant'
    bl_idname = 'BLENDERASSISTANT_PT_text_panel'
    bl_space_type = 'TEXT_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'Assistant'

    def draw(self, context):
        BLENDERASSISTANT_PT_Panel.draw(self, context)


CLASSES = (BLENDERASSISTANT_Preferences, BLENDERASSISTANT_Attachment, BLENDERASSISTANT_Settings,
           BLENDERASSISTANT_OT_CodexAttach, BLENDERASSISTANT_OT_RemoveAttachment, BLENDERASSISTANT_OT_Connect,
           BLENDERASSISTANT_OT_Send, BLENDERASSISTANT_OT_ApplyAction, BLENDERASSISTANT_OT_Attach,
           BLENDERASSISTANT_OT_Detach, BLENDERASSISTANT_OT_Answer,
           BLENDERASSISTANT_OT_Control,
           BLENDERASSISTANT_PT_Panel, BLENDERASSISTANT_PT_TextPanel)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.blender_assistant = bpy.props.PointerProperty(type=BLENDERASSISTANT_Settings)
    bpy.app.handlers.load_pre.append(stop_for_load)
    if hasattr(bpy.app.handlers, 'exit_pre'):
        bpy.app.handlers.exit_pre.append(stop_for_load)


def unregister():
    disconnect()
    for handlers in (bpy.app.handlers.load_pre, getattr(bpy.app.handlers, 'exit_pre', [])):
        if stop_for_load in handlers:
            handlers.remove(stop_for_load)
    del bpy.types.WindowManager.blender_assistant
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
