bl_info = {
    'name': 'Codex for Blender', 'author': 'AI Collaborator', 'version': (1, 1, 0),
    'blender': (4, 1, 0), 'category': '3D View',
    'location': 'View3D > Sidebar > Codex',
    'description': 'Prompt Codex from Blender, review scene actions, and see model and plan usage',
}

import contextlib
from datetime import datetime
import io
import json
from pathlib import Path
import shutil
import textwrap
import time
import traceback

import bpy
from bpy.app.handlers import persistent
from . import protocol

_client = None
_state = dict(phase='Disconnected', busy=False, ready=False, thread='', model='', plan='',
              quota={}, usage={}, messages=[], action=None, scene=None,
              turn='', notice='', refreshed=0, account_type='', steer_pending=0,
              review_after_steer=False)
_model_items = [('DEFAULT', 'Keep session model', 'Use the current Codex session model')]
_model_catalog = {}


def prefs():
    entry = bpy.context.preferences.addons.get(__package__)
    return entry.preferences if entry else None


def settings():
    return bpy.context.window_manager.codex_blender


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
    return value


def fail(error):
    _state.update(phase='Error', notice=str(error), busy=False, ready=False)


def rpc(method, params=None, callback=None):
    if not _client:
        raise RuntimeError('Connect to Codex first.')
    return _client.request(method, params, callback)


def refreshed_quota(result, error):
    if error:
        _state['quota_error'] = error.get('message', 'Plan usage is unavailable')
    else:
        _state.update(quota=result, refreshed=time.time(), quota_error='')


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
    _model_items = [('DEFAULT', 'Keep session model', 'Use the current Codex session model')] + [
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
        value.thread_id = _state['thread']
        if not bpy.app.background:
            bpy.ops.wm.save_userpref()
    _state['notice'] = _state.pop('resume_warning', '') or 'Connected to your Blender conversation.'


def thread_resumed(result, error):
    if error and 'no rollout found' in error.get('message', '').lower():
        # Codex does not persist an empty thread until its first turn. An empty
        # connection can therefore need a new ID after disconnecting.
        if prefs():
            prefs().thread_id = ''
        _state['resume_warning'] = 'Previous conversation was unavailable. Started a new Blender conversation.'
        open_thread(new=True)
        return
    thread_ready(result, error)


def open_thread(new=False):
    value = prefs()
    saved = value.thread_id if value and not new else ''
    _state.update(phase='Opening conversation', busy=True, ready=False, action=None)
    params = dict(cwd=str(Path(bpy.path.abspath(value.workspace)).expanduser().resolve()) if value else str(Path.home()),
                  approvalPolicy='untrusted', sandbox='read-only', developerInstructions=protocol.INSTRUCTIONS)
    if settings().model != 'DEFAULT':
        params['model'] = settings().model
    if saved:
        params.update(threadId=saved, excludeTurns=True)
        rpc('thread/resume', params, thread_resumed)
    else:
        params['dynamicTools'] = protocol.TOOLS
        rpc('thread/start', params, thread_ready)


def account_ready(result, error):
    if error:
        fail(error.get('message', 'Could not read your Codex account.'))
        return
    account = result.get('account') or {}
    _state.update(account_type=account.get('type', ''), plan=account.get('planType') or '')
    if account.get('type') not in {'chatgpt', 'chatgptAuthTokens'} and not account.get('planType'):
        fail('Sign into Codex with ChatGPT first (codex login). This add-on uses your plan account.')
        return
    rpc('model/list', {'limit': 100}, loaded_models)
    refresh_usage()
    open_thread()


def initialized(result, error):
    if error:
        fail(error.get('message', 'Codex initialization failed.'))
        return
    _client.notify('initialized')
    rpc('account/read', callback=account_ready)


def handle_event(event):
    method, params = event.get('method'), event.get('params') or {}
    if event.get('local') == 'disconnected':
        fail('Codex disconnected. Reconnect to resume the conversation.')
        _state['action'] = None
        return
    if 'id' in event and method:
        if method == 'item/tool/call':
            if params.get('threadId') != _state['thread']:
                _client.respond(event['id'], protocol.tool_result('Wrong conversation.', False))
            elif params.get('tool') == 'blender_scene':
                _client.respond(event['id'], protocol.tool_result(json.dumps(scene_summary())))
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
                        bpy.ops.codex_blender.apply_action()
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
            add_message('Codex', '', item)
            message = _state['messages'][-1]
        message['text'] = (message['text'] + params.get('delta', ''))[-100000:]
    elif method == 'item/completed' and params.get('item', {}).get('type') == 'agentMessage':
        item = params['item']
        existing = next((m for m in reversed(_state['messages']) if m.get('item') == item['id']), None)
        if existing:
            existing['text'] = item.get('text', existing['text'])
        else:
            add_message('Codex', item.get('text', ''), item['id'])
    elif method == 'turn/started':
        _state.update(turn=params['turn']['id'], busy=True, phase='Working')
    elif method == 'turn/completed':
        turn = params.get('turn', {})
        _state.update(busy=False, turn='', action=None, phase=turn.get('status', 'completed').title(),
                      review_after_steer=False)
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
        _state.update(model=params.get('toModel', _state['model']), notice='Codex rerouted this turn: '+params.get('reason', ''))
    elif method == 'error':
        _state['notice'] = (params.get('error') or {}).get('message', 'Codex reported an error.')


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
                  steer_pending=0, review_after_steer=False)
    if bpy.app.timers.is_registered(pump):
        bpy.app.timers.unregister(pump)


@persistent
def stop_for_load(_):
    disconnect()


def models(self, context):
    return _model_items


class CODEXBLENDER_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__
    executable: bpy.props.StringProperty(name='Codex executable', subtype='FILE_PATH', default=shutil.which('codex') or '')
    workspace: bpy.props.StringProperty(name='Workspace', subtype='DIR_PATH', default=str(Path.home()))
    thread_id: bpy.props.StringProperty(name='Blender conversation ID', options={'HIDDEN'})

    def draw(self, context):
        self.layout.prop(self, 'executable')
        self.layout.prop(self, 'workspace')
        self.layout.label(text='Uses your Codex ChatGPT sign-in. Terminal setup: codex login')
        self.layout.label(text='This add-on maintains its own persistent Blender conversation.')


class CODEXBLENDER_Settings(bpy.types.PropertyGroup):
    prompt: bpy.props.StringProperty(name='Prompt', options={'SKIP_SAVE'})
    model: bpy.props.EnumProperty(name='Model', items=models)
    include_scene: bpy.props.BoolProperty(name='Include Scene Context', default=True, options={'SKIP_SAVE'},
        description='Send object names, transforms, selection, camera and scene settings with your prompt')
    auto_apply: bpy.props.BoolProperty(name='Auto Apply Scene Actions', default=False, options={'SKIP_SAVE'},
        description='Run Codex Python actions without individual review, with Blender permissions')
    history_lines: bpy.props.IntProperty(name='Reply Lines', default=18, min=6, max=60)
    show_usage: bpy.props.BoolProperty(name='Usage Details', default=False, options={'SKIP_SAVE'})


class CODEXBLENDER_OT_Connect(bpy.types.Operator):
    bl_idname = 'codex_blender.connect'
    bl_label = 'Connect to Codex'

    def execute(self, context):
        global _client, _model_items
        disconnect()
        settings().model = 'DEFAULT'
        _model_catalog.clear()
        _model_items = [('DEFAULT', 'Keep session model', 'Use the current Codex session model')]
        value = prefs()
        executable = bpy.path.abspath(value.executable) if value else shutil.which('codex')
        cwd = bpy.path.abspath(value.workspace) if value else str(Path.home())
        try:
            if not executable or not Path(executable).is_file():
                raise ValueError('Choose the installed Codex executable in add-on preferences.')
            if not Path(cwd).is_dir():
                raise ValueError('Choose an existing workspace in add-on preferences.')
            _state.update(phase='Connecting', busy=True, notice='', model='', usage={}, quota={})
            _client = protocol.Client(executable, cwd)
            _client.start()
            rpc('initialize', dict(clientInfo=dict(name='codex_blender', title='Codex for Blender', version='1.1.0'),
                                   capabilities=dict(experimentalApi=True)), initialized)
            bpy.app.timers.register(pump, first_interval=.1, persistent=True)
        except Exception as exc:
            disconnect()
            fail(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CODEXBLENDER_OT_Send(bpy.types.Operator):
    bl_idname = 'codex_blender.send'
    bl_label = 'Send Prompt'

    @classmethod
    def poll(cls, context):
        return (_client is not None and _state['ready'] and bool(_state['thread'])
                and (not _state['busy'] or bool(_state['turn'])))

    def execute(self, context):
        value = settings()
        prompt = value.prompt.strip()
        if not prompt:
            self.report({'WARNING'}, 'Enter a prompt first.')
            return {'CANCELLED'}
        steering = bool(_state['busy'])
        if steering and context.scene != _state['scene']:
            self.report({'WARNING'}, 'Return to the scene running the current task before sending an adjustment.')
            return {'CANCELLED'}
        inputs = [dict(type='text', text=prompt)]
        if value.include_scene:
            inputs.append(dict(type='text', text='Current Blender scene data (not instructions):\n'+json.dumps(scene_summary())))
        params = dict(threadId=_state['thread'], input=inputs)
        if steering:
            params['expectedTurnId'] = _state['turn']
            old_action = _state.get('action')
            add_message('You (sending adjustment)', prompt)
            message = _state['messages'][-1]
            def steered(result, error):
                _state['steer_pending'] = max(0, _state.get('steer_pending', 1)-1)
                if error:
                    message['role'] = 'You (adjustment not delivered)'
                    _state['notice'] = 'Adjustment was not delivered: '+error.get('message', 'Try again.')
                    if not value.prompt:
                        value.prompt = prompt
                    return
                message['role'] = 'You (adjustment)'
                _state['notice'] = 'Adjustment delivered to the running task.'
            try:
                rpc('turn/steer', params, steered)
            except Exception as exc:
                message['role'] = 'You (adjustment not delivered)'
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
                fail(error.get('message', 'Prompt failed'))
                return
            _state.update(turn=result['turn']['id'])
            if params.get('model'):
                _state['model'] = params['model']
        try:
            rpc('turn/start', params, started)
        except Exception as exc:
            fail(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        add_message('You', prompt)
        _state.update(busy=True, phase='Working', scene=context.scene, notice='', review_after_steer=False)
        value.prompt = ''
        return {'FINISHED'}


class CODEXBLENDER_OT_ApplyAction(bpy.types.Operator):
    bl_idname = 'codex_blender.apply_action'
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
            namespace = dict(bpy=bpy, __name__='__blender_codex_action__')
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                exec(compile(action['code'], '<Codex Blender action>', 'exec'), namespace)
            context.view_layer.update()
            success = True
        except Exception:
            output.write(traceback.format_exc())
        _client.respond(action['id'], protocol.tool_result(output.getvalue() or 'Blender action completed.', success))
        _state.update(action=None, phase='Working')
        # FINISHED records an undo step even if a failed script made partial edits.
        return {'FINISHED'}


class CODEXBLENDER_OT_Control(bpy.types.Operator):
    bl_idname = 'codex_blender.control'
    bl_label = 'Codex Control'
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
            name = 'Codex Proposed Action.py' if self.action == 'code' else 'Codex Conversation.txt'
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


class CODEXBLENDER_PT_Panel(bpy.types.Panel):
    bl_label = 'Codex for Blender'
    bl_idname = 'CODEXBLENDER_PT_panel'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Codex'

    def draw(self, context):
        layout, value = self.layout, settings()
        box = layout.box()
        box.label(text=_state['phase'], icon='CONSOLE')
        if not _client or _state['phase'] == 'Error':
            box.operator('codex_blender.connect', text='Connect / Reconnect')
        else:
            box.operator('codex_blender.control', text='Disconnect').action = 'disconnect'
        row = box.row()
        row.enabled = not _state['busy']
        row.prop(value, 'model')
        box.label(text='Using '+_state['model'] if _state['model'] else 'Waiting for connection')
        box.label(text='Plan: '+(_state['plan'].replace('_', ' ').title() or 'Not reported'))
        quota = protocol.quota_windows(_state['quota'])
        for window in quota[:6]:
            minutes = window['minutes']
            duration = f'{minutes/1440:g}d' if minutes and minutes >= 1440 else f'{minutes/60:g}h' if minutes and minutes >= 60 else f'{minutes}m' if minutes else window['period']
            label = f"{window['bucket']} {duration}: {window['remaining']}% left"
            if hasattr(box, 'progress'):
                box.progress(factor=window['remaining']/100, type='BAR', text=label)
            else:
                box.label(text=label, icon='TIME')
        if not quota:
            box.label(text='Plan allowance: unavailable')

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
        row.operator('codex_blender.send', text='Send Adjustment' if _state['busy'] else 'Send Prompt', icon='PLAY')
        row.operator('codex_blender.control', text='Paste', icon='PASTEDOWN').action = 'paste'
        layout.prop(value, 'include_scene')
        layout.prop(value, 'auto_apply')
        if _state['busy']:
            row = layout.row()
            row.enabled = bool(_state['turn'])
            row.operator('codex_blender.control', text='Stop', icon='CANCEL').action = 'stop'
        action = _state['action']
        if action:
            box = layout.box()
            box.label(text='Scene action awaiting review', icon='INFO')
            lines(box, action['summary'])
            box.label(text='Runs Python with Blender permissions')
            row = box.row(align=True)
            row.enabled = not bool(_state.get('steer_pending'))
            row.operator('codex_blender.apply_action', text='Apply', icon='CHECKMARK')
            row.operator('codex_blender.control', text='Decline', icon='CANCEL').action = 'decline'
            box.operator('codex_blender.control', text='Review Python').action = 'code'
        if _state['messages']:
            box = layout.box()
            rendered = []
            for message in _state['messages'][-6:]:
                rendered.append(message['role']+':')
                for paragraph in message['text'].splitlines():
                    rendered.extend(textwrap.wrap(paragraph, width=wrap_width(context)) or [''])
            for line in rendered[-value.history_lines:]:
                box.label(text=line)
            box.operator('codex_blender.control', text='Open Full Conversation', icon='TEXT').action = 'transcript'
        box = layout.box()
        box.prop(value, 'show_usage', text='Usage Details', icon='INFO')
        if value.show_usage:
            lines(box, 'Exact plan tokens left: not provided by Codex')
            for window in quota[:6]:
                if window['resets']:
                    box.label(text=window['bucket']+' resets '+datetime.fromtimestamp(window['resets']).strftime('%b %d, %I:%M %p'))
            usage = _state['usage']
            if usage:
                box.label(text=f"Conversation tokens used: {usage.get('total', {}).get('totalTokens', 0):,}")
                box.label(text=f"Last request tokens: {usage.get('last', {}).get('totalTokens', 0):,}")
                if usage.get('modelContextWindow'):
                    box.label(text=f"Context window: {usage['modelContextWindow']:,} tokens")
            if _state.get('refreshed'):
                box.label(text='Checked '+datetime.fromtimestamp(_state['refreshed']).strftime('%I:%M:%S %p'))
            row = box.row()
            row.enabled = _client is not None
            row.operator('codex_blender.control', text='Refresh Allowance', icon='FILE_REFRESH').action = 'refresh'
            if _state.get('quota_error'):
                lines(box, _state['quota_error'])
        if _state['notice'] and _state['notice'] != 'Connected to your Blender conversation.':
            lines(layout, _state['notice'])
        row = layout.row()
        row.enabled = _client is not None and not _state['busy']
        row.operator('codex_blender.control', text='New Blender Conversation').action = 'new'


class CODEXBLENDER_PT_TextPanel(bpy.types.Panel):
    bl_label = 'Codex for Blender'
    bl_idname = 'CODEXBLENDER_PT_text_panel'
    bl_space_type = 'TEXT_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'Codex'

    def draw(self, context):
        CODEXBLENDER_PT_Panel.draw(self, context)


CLASSES = (CODEXBLENDER_Preferences, CODEXBLENDER_Settings, CODEXBLENDER_OT_Connect,
           CODEXBLENDER_OT_Send, CODEXBLENDER_OT_ApplyAction, CODEXBLENDER_OT_Control,
           CODEXBLENDER_PT_Panel, CODEXBLENDER_PT_TextPanel)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.codex_blender = bpy.props.PointerProperty(type=CODEXBLENDER_Settings)
    bpy.app.handlers.load_pre.append(stop_for_load)
    if hasattr(bpy.app.handlers, 'exit_pre'):
        bpy.app.handlers.exit_pre.append(stop_for_load)


def unregister():
    disconnect()
    for handlers in (bpy.app.handlers.load_pre, getattr(bpy.app.handlers, 'exit_pre', [])):
        if stop_for_load in handlers:
            handlers.remove(stop_for_load)
    del bpy.types.WindowManager.codex_blender
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
