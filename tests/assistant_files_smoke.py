"""Factory Blender: Codex attachment UI, transport and read authorization; no network."""
from pathlib import Path
import json
import sys
import tempfile

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import blender_assistant as addon

addon.register()

class Client:
    def __init__(self):
        self.requests, self.replies = [], []
    def request(self, method, params, callback):
        self.requests.append((method, params, callback))
    def respond(self, rid, result):
        self.replies.append((rid, result))
    def close(self):
        pass

client = Client()
addon._client = client
addon._state.update(thread='files-fixture', ready=True, scene=bpy.context.scene)

with tempfile.TemporaryDirectory(prefix='assistant files ') as directory:
    root = Path(directory).resolve()
    (root/'read me.txt').write_text('ATTACHMENT_TEXT_TOKEN')
    (root/'asset.unknown').write_bytes(b'\x00BINARY_TOKEN\xff')
    assert addon.prompt_files('@"'+str(root/'read me.txt')+'"', root, mentions_only=True) == [str(root/'read me.txt')]
    assert addon.prompt_files(str(root/'asset.unknown'), root, mentions_only=True) == []
    image = bpy.data.images.new('Reference', width=4, height=4)
    image.filepath_raw = str(root/'visual.png')
    image.file_format = 'PNG'
    image.save()
    assert bpy.ops.blender_assistant.codex_attach(directory=str(root), files=[
        dict(name=name) for name in ('read me.txt', 'asset.unknown', 'visual.png')]) == {'FINISHED'}
    assert len(addon.settings().attachments) == 3
    addon.settings().prompt = 'Inspect the files only.'
    assert bpy.ops.blender_assistant.send() == {'FINISHED'}
    method, params, accept = client.requests[-1]
    assert method == 'turn/start'
    assert any(item['type']=='localImage' and item['path']==str(root/'visual.png') for item in params['input'])
    wire = json.dumps(params)
    assert 'ATTACHMENT_TEXT_TOKEN' in wire and 'asset.unknown' in wire
    assert 'BINARY_TOKEN' not in wire and 'localFile' not in wire
    (root/'next.txt').write_text('Next draft')
    bpy.ops.blender_assistant.codex_attach(filepath=str(root/'next.txt'))
    accept({'turn': {'id': 'files-turn'}}, None)
    assert [Path(item.filepath).name for item in addon.settings().attachments] == ['next.txt']
    records = addon._file_records[('CODEX', 'files-fixture')]
    binary = next(item for item in records if item['filename']=='asset.unknown')
    addon.handle_event(dict(id=71, method='item/tool/call', params=dict(
        threadId='files-fixture', tool='blender_read_attachment',
        arguments=dict(attachment_id=binary['id'], format='hex'))))
    assert client.replies[-1][1]['success']
    body = json.loads(client.replies[-1][1]['contentItems'][0]['text'])
    assert body['ok'] and body['format']=='hex'
    addon.handle_event(dict(id=72, method='item/tool/call', params=dict(
        threadId='files-fixture', tool='blender_read_attachment',
        arguments=dict(attachment_id='unknown-id'))))
    assert not client.replies[-1][1]['success']
    addon.settings().prompt = 'Use this additional file.'
    assert bpy.ops.blender_assistant.send() == {'FINISHED'}
    method, params, rejected = client.requests[-1]
    assert method == 'turn/steer' and params['expectedTurnId']=='files-turn'
    assert 'Next draft' in json.dumps(params)
    rejected(None, {'message': 'Fixture failure'})
    assert len(addon.settings().attachments)==1, 'Failed delivery must retain attachments'
    assert addon.settings().prompt == 'Use this additional file.'
    addon._state.update(busy=False, turn='')
    addon.settings().provider = 'CLAUDE'
    addon._client = client
    addon._state.update(thread='claude-fixture', ready=True)
    addon.settings().prompt = 'No Codex attachments here.'
    assert bpy.ops.blender_assistant.send() == {'FINISHED'}
    assert 'Next draft' not in json.dumps(client.requests[-1][1])
    assert 'next.txt' not in json.dumps(client.requests[-1][1])

addon.unregister()
print('PASS: unfiltered multi-file picker, native images, text/binary references, scoped reads, steering, failure recovery and provider isolation')
