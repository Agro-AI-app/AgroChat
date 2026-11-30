"""Disposable, browser-backed workspace test; no model or embedding requests."""

import base64
import os
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from run_smoke import project, stop, url, wait_ready
from smoke import PASSWORD, conversation, registration


def checked(response):
    assert response.ok, (response.status, response.url, response.text())
    return response.json()


def serve():
    import uvicorn
    from fastapi import Depends
    from fastapi.routing import APIRouter
    from agrochat.app import app, chat_middleware
    from open_webui.socket.main import SESSION_POOL
    from open_webui.utils.auth import get_verified_user

    router = APIRouter()

    @router.post('/test/workspace')
    async def execute(body: dict, user=Depends(get_verified_user)):
        session = next(sid for sid, value in SESSION_POOL.items() if value['id'] == user.id)
        metadata = {**body['metadata'], 'user_id': user.id, 'session_id': session, 'message_id': str(uuid4())}
        call = await chat_middleware.get_event_call(metadata)
        return await call({'type': 'execute:python', 'data': {
            'session_id': session, 'id': str(uuid4()), 'code': body['code'], 'files': body.get('files', []),
        }})

    @router.post('/test/replay')
    async def replay(body: dict, user=Depends(get_verified_user)):
        return await chat_middleware.convert_url_images_to_base64(body, user=user)

    spa = app.router.routes.pop()
    app.include_router(router)
    app.router.routes.append(spa)
    uvicorn.run(app, host='127.0.0.1', port=8091, access_log=False)


def check():
    color = (45, 100, 180, 155)
    buffer = BytesIO()
    Image.new('RGBA', (4, 3), color).save(buffer, 'PNG')
    png = buffer.getvalue()
    png64 = base64.b64encode(png).decode()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=shutil.which('google-chrome'))
        page = browser.new_page(base_url=url)
        other = browser.new_context(base_url=url)
        errors = []
        page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('requestfailed', lambda request: errors.append((request.url, request.failure)))
        for client, name in ((page.request, 'Workspace'), (other.request, 'Other')):
            headers = {'Origin': url}
            profile = checked(client.post('/agrochat/api/profiles', data=registration(name), headers=headers))
            session = checked(client.post('/agrochat/api/login', headers=headers,
                                          data={'profile_id': profile['id'], 'password': PASSWORD}))
            if name == 'Workspace':
                page.add_init_script(f'localStorage.setItem("token", "{session["token"]}")')

        upload = {'file': {'name': 'source.png', 'mimeType': 'image/png', 'buffer': png}}
        owner_file, other_file = [checked(client.post('/api/v1/files/?process=false', multipart=upload))['id']
                                  for client in (page.request, other.request)]
        chat_data = conversation('Workspace', 'Use the attached image.')
        root = chat_data['history']['currentId']
        messages = chat_data['history']['messages']
        messages[root]['files'] = [{'type': 'file', 'id': owner_file, 'url': owner_file, 'content_type': 'image/png'}]
        follow_up = str(uuid4())
        messages[follow_up] = {'id': follow_up, 'parentId': root, 'role': 'user', 'content': 'Convert it.'}
        chat_data['history']['currentId'] = follow_up
        chat = checked(page.request.post('/api/v1/chats/new', data={'chat': chat_data}))['id']
        with page.expect_websocket(predicate=lambda ws: '/ws/socket.io/' in ws.url):
            page.goto(f'/c/{chat}')
        expect(page.locator('#chat-input')).to_be_visible(timeout=30_000)

        def execute_result(code, metadata=None, files=None, timeout=90_000):
            return checked(page.request.post('/test/workspace', data={
                'metadata': metadata or {'chat_id': chat}, 'code': code, 'files': files or [],
            }, timeout=timeout))

        def execute(code, metadata=None, files=None):
            result = execute_result(code, metadata, files)
            assert not result.get('stderr') and not result.get('error'), (result, errors)
            return result['stdout'].strip()

        # Like the composer, omit the image from the top-level completion files.
        # Also check that supplying a different profile's file ID does not mount it.
        values = execute('''from PIL import Image
import base64, os
print(os.listdir('/attachments'))
print(base64.b64encode(open('/attachments/source.png', 'rb').read()).decode())
Image.open('/attachments/source.png').save('/mnt/uploads/converted.tif')''',
            {'chat_id': chat, 'user_message_id': follow_up}, [{'type': 'file', 'id': other_file}]).splitlines()
        assert values == ["['source.png']", png64], values
        # A fresh execution has no previous input, but the output is still available.
        tiff = execute('''import os, base64
assert not os.listdir('/attachments')
print(base64.b64encode(open('/mnt/uploads/converted.tif', 'rb').read()).decode())''')
        with Image.open(BytesIO(base64.b64decode(tiff))) as image:
            assert image.format == 'TIFF' and image.size == (4, 3) and image.getpixel((0, 0)) == color

        inline = {'type': 'image', 'name': 'inline.png', 'url': 'data:image/png;base64,' + png64}
        assert execute("import base64; print(base64.b64encode(open('/attachments/inline.png', 'rb').read()).decode())",
                       {'chat_id': chat, 'user_message': {'files': [inline]}}) == png64

        # A lost backing file still has a DB record, as with uploads made on an old container replica.
        missing = checked(page.request.post('/api/v1/files/?process=false', multipart={
            'file': {**upload['file'], 'name': 'missing.png'},
        }))
        missing_id = missing['id']
        stored_file = checked(page.request.get(f'/api/v1/files/{missing_id}'))
        Path(stored_file['path']).unlink()
        missing_url = f'/api/v1/files/{missing_id}/content'
        assert page.request.get(missing_url).status == 404
        replay = checked(page.request.post('/test/replay', data={'messages': [
            {'role': 'user', 'content': [
                {'type': 'text', 'text': 'Please use these images.'},
                {'type': 'image_url', 'image_url': {'url': missing_id}},
                {'type': 'image_url', 'image_url': {'url': missing_url}},
                {'type': 'image_url', 'image_url': {'url': owner_file}},
            ]},
            {'role': 'user', 'content': 'Add it to the workspace.'},
        ]}))['messages']
        parts = replay[0]['content']
        assert parts[0]['text'] == 'Please use these images.'
        assert all(p['type'] == 'text' and 'reattach' in p['text'] for p in parts[1:3]), parts
        assert parts[3]['image_url']['url'] == inline['url'], parts[3]
        assert replay[1]['content'] == 'Add it to the workspace.'

        # A fresh attachment can still be saved when older files are gone.
        result = execute_result('''from pathlib import Path
data = Path('/attachments/source.png').read_bytes()
print(Path('/mnt/uploads/source.png').write_bytes(data))''',
                                files=[{'type': 'file', 'id': missing_id}, {'type': 'file', 'id': owner_file}])
        assert result['stdout'].strip() == str(len(png)) and 'missing.png' in result['stderr'], result

        # Simulate a content download that never responds; shorten just the browser deadline.
        page.evaluate('''() => {
            const timeout = AbortSignal.timeout;
            AbortSignal.timeout = ms => timeout.call(AbortSignal, ms === 20000 ? 100 : ms);
        }''')
        page.route(missing_url, lambda route: None)
        with page.expect_request(lambda r: r.url == url + missing_url):
            result = execute_result('import os; print(os.listdir("/attachments"))',
                                    files=[{'type': 'file', 'id': missing_id}], timeout=5_000)
        assert 'missing.png' in result['stderr'] and result['stdout'].strip() == '[]', result
        page.unroute(missing_url)

        # Exercise the native composer: the TIFF should arrive as a stored file reference,
        # without sending a TIFF image to the model or asking RAG to extract it.
        expected = base64.b64decode(tiff)
        uploads = [{'name': name, 'mimeType': mime, 'buffer': expected}
                   for name, mime in (('field.tif', 'image/tiff'), ('sample.TIFF', 'application/octet-stream'))]
        with page.expect_file_chooser() as chooser:
            page.get_by_role('button', name='More', exact=True).click()
            page.get_by_role('menuitem', name='Upload Files').click()
        chooser.value.set_files(uploads)
        for upload in uploads:
            expect(page.get_by_text(upload['name'], exact=True)).to_be_visible()
        page.route('**/api/chat/completions', lambda route: route.fulfill(json={'task_id': 'workspace-test'}))
        with page.expect_request('**/api/chat/completions') as sent:
            page.locator('#chat-input').fill('Convert the TIFF to PNG.')
            page.locator('#chat-input').press('Enter')
        payload = sent.value.post_data_json
        files = payload['user_message']['files']
        assert {(file['type'], file['name'], file['content_type']) for file in files} == {
            ('file', upload['name'], 'application/octet-stream') for upload in uploads
        }
        assert {file['id'] for file in payload['files']} >= {file['id'] for file in files}
        for file in files:
            download = page.request.get(f"/api/v1/files/{file['id']}/content")
            assert download.ok and download.body() == expected
        png_result = execute('''from PIL import Image
from io import BytesIO
import base64
out = BytesIO()
Image.open('/attachments/field.tif').save(out, 'PNG')
print(base64.b64encode(out.getvalue()).decode())''', {'chat_id': chat, 'user_message': payload['user_message']})
        with Image.open(BytesIO(base64.b64decode(png_result))) as image:
            assert image.format == 'PNG' and image.size == (4, 3) and image.getpixel((0, 0)) == color

        page.goto('/projects')
        page.locator('#new-project').click()
        dialog = page.get_by_role('dialog', name='New project')
        dialog.get_by_label('Name', exact=True).fill('TIFF context')
        dialog.locator('input[type=file]').set_input_files(uploads[:1])
        with page.expect_response(lambda response: response.url == f'{url}/api/v1/folders/'
                                  and response.request.method == 'POST') as created:
            dialog.get_by_role('button', name='Create project').click()
        assert created.value.ok
        page.wait_for_url('**/folders/*')
        folder_id = page.url.rsplit('/', 1)[-1]
        stored = checked(page.request.get(f'/api/v1/folders/{folder_id}'))['data']['files']
        assert [file['name'] for file in stored] == ['field.tif']
        assert page.request.get(f"/api/v1/files/{stored[0]['id']}/content").body() == expected
        browser.close()


if __name__ == '__main__':
    if '--serve' in sys.argv:
        serve()
    else:
        with tempfile.TemporaryDirectory(prefix='agrochat-workspace-') as data:
            env = {**os.environ, 'DATA_DIR': data, 'AGROCHAT_ORIGIN': url, 'STORAGE_PROVIDER': 'local',
                   'AZURE_CHAT_API_KEY': 'test', 'AZURE_EMBEDDING_API_KEY': 'test',
                   'AGROCHAT_ENROLLMENT_CODE': registration('Workspace')['enrollment_code'],
                   'DATABASE_URL': f'sqlite:///{data}/webui.db', 'VECTOR_DB': 'chroma',
                   'PYTHONPATH': str(project)}
            with (Path(data) / 'server.log').open('w+') as log:
                server = subprocess.Popen([sys.executable, __file__, '--serve'], env=env, stdout=log, stderr=log)
                try:
                    wait_ready(server)
                    check()
                except Exception:
                    log.seek(0)
                    print(''.join(deque(log, maxlen=25)), file=sys.stderr)
                    raise
                finally:
                    stop(server)
        print('Workspace: PNG/TIFF conversion, missing-image replay, and attachment error handling verified.')
