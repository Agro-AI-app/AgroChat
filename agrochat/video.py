"""Managed Fal queue and source-preserving edits for chat-owned video outputs."""
import asyncio
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from starlette.datastructures import Headers, UploadFile

BASE = 'https://agro-video.services.ai.azure.com/providers/falai/v1'
MODELS = {'Fal-Kling-V3-Pro': 'kling/v3/pro', 'Fal-MiniMax-H3-Max-Turbo': 'minimax/h3-max-turbo',
          'Fal-MiniMax-H3-Max': 'minimax/h3-max'}
FILTERS = {'none': None, 'grayscale': 'hue=s=0', 'mirror': 'hflip', 'rotate_clockwise': 'transpose=clock'}
MAX_BYTES = 64 * 1024 * 1024


async def generate(model, prompt, output, progress=None):
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 2500:
        raise ValueError('Supply a video prompt of 1–2500 characters.')
    endpoint = f'{BASE}/{MODELS[model]}'
    payload = {'model': model, 'prompt': prompt, 'aspect_ratio': '16:9', 'duration': '5'}
    if model.startswith('Fal-MiniMax'):
        payload.update(duration=5, resolution='768P', prompt_expansion_mode='balanced')
    async with httpx.AsyncClient(headers={'api-key': os.environ['AZURE_VIDEO_API_KEY']}, timeout=45) as client:
        try:
            job = (await client.post(endpoint + '/text-to-video', json=payload)).raise_for_status().json()
            result_url = f"{endpoint}/requests/{UUID(job['request_id'])}"
            started = time.monotonic()
            previous = None
            async with asyncio.timeout(900):
                while True:
                    result = (await client.get(result_url + '/status')).raise_for_status().json()
                    if result.get('error') or result.get('status') not in {'IN_QUEUE', 'IN_PROGRESS', 'COMPLETED'}:
                        raise ValueError('Fal could not complete the video request.')
                    elapsed = int(time.monotonic() - started)
                    state = (result['status'], elapsed // 30)
                    if progress and state != previous:
                        label = {'IN_QUEUE': 'Queued', 'IN_PROGRESS': 'Generating', 'COMPLETED': 'Downloading'}[state[0]]
                        await progress(f'{label} · {model} · {elapsed // 60}:{elapsed % 60:02d}')
                        previous = state
                    if result['status'] == 'COMPLETED':
                        break
                    await asyncio.sleep(4)
                video = (await client.get(result_url)).raise_for_status().json()['video']
                asset = urlsplit(video['url'])
                if (asset.scheme, asset.netloc) != ('https', urlsplit(BASE).netloc) or not asset.path.startswith('/providers/falai/v1/assets/'):
                    raise ValueError('Unexpected Fal video asset location.')
                async with client.stream('GET', video['url']) as response:
                    response.raise_for_status()
                    with output.open('wb') as f:
                        async for chunk in response.aiter_bytes():
                            if f.tell() + len(chunk) > MAX_BYTES:
                                raise ValueError('Video exceeds the 64 MiB limit.')
                            f.write(chunk)
        except (TimeoutError, httpx.TimeoutException):
            raise ValueError('Timed out waiting for Fal. No video was attached.') from None
        except (httpx.HTTPError, KeyError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 'invalid response'
            raise ValueError(f'Fal video request failed ({status}).') from None


async def edit(source, output, effect, start, duration, mute):
    if effect not in FILTERS or not 0 <= start < 5 or not 0 < duration <= 5:
        raise ValueError('Select a supported effect and a time range within a five-second clip.')
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        from imageio_ffmpeg import get_ffmpeg_exe
        ffmpeg = get_ffmpeg_exe()
    args = ['-nostdin', '-loglevel', 'error', '-ss', str(start), '-i', str(source), '-t', str(duration), '-map', '0:v:0']
    if FILTERS[effect]:
        args += ['-vf', FILTERS[effect]]
    args += ['-an'] if mute else ['-map', '0:a?', '-c:a', 'aac']
    proc = await asyncio.create_subprocess_exec(ffmpeg, *args, '-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast',
                                                '-movflags', '+faststart', str(output))
    try:
        if await asyncio.wait_for(proc.wait(), 120) or output.stat().st_size < 1024:
            raise ValueError('Could not edit that clip. Check that the trim starts before its end.')
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def video_tools(request, params, model):
    from open_webui.models.chats import Chats
    from open_webui.models.files import Files
    from open_webui.models.users import UserModel
    from open_webui.routers.files import upload_file_handler
    from open_webui.storage.provider import Storage

    user = UserModel(**params['__user__'])
    chat, message = params['__chat_id__'], params.get('__message_id__')

    async def attach(path):
        with path.open('rb') as stream:
            file = await upload_file_handler(request, UploadFile(stream, filename=path.name, headers=Headers({
                'content-type': 'video/mp4'})), metadata={}, process=False, user=user)
        await Files.update_file_data_by_id(file.id, {'agrochat_video_chat': chat, 'status': 'completed',
                                                    'agrochat_video_since': int(time.time())})
        entry = {'type': 'file', 'id': file.id, 'name': path.name, 'url': f'/api/v1/files/{file.id}/content',
                 'content_type': 'video/mp4', 'size': file.meta['size']}
        attachments = [entry]
        if message and await Chats.get_chat_by_id_and_user_id(chat, user.id):
            attachments = await Chats.add_message_files_by_id_and_message_id(chat, message, attachments) or attachments
        if emit := params.get('__event_emitter__'):
            await emit({'type': 'chat:message:files', 'data': {'files': attachments}})
        return json.dumps({'file_id': file.id, 'video_url': entry['url']})

    async def generate_video(prompt: str):
        async def progress(text, done=False):
            if emit := params.get('__event_emitter__'):
                await emit({'type': 'status', 'data': {'description': text, 'done': done}})

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / f'{model}.mp4'
            try:
                await generate(model, prompt, path, progress)
                result = await attach(path)
            except Exception:
                await progress('Video generation failed', True)
                raise
            await progress('Video ready', True)
            return result

    async def edit_video(file_id: str, effect: str = 'none', start: float = 0, duration: float = 5, mute: bool = False):
        file = await Files.get_file_by_id_and_user_id(file_id, user.id)
        if not file or (file.data or {}).get('agrochat_video_chat') != chat:
            raise ValueError('Choose a video generated or edited in this chat.')
        if file.data.get('agrochat_video_expired'):
            raise ValueError(f'{file.filename} expired after inactivity. Only the filename remains; there is no footage to edit.')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'Edited-video.mp4'
            await edit(await asyncio.to_thread(Storage.get_file, file.path), path, effect, start, duration, mute)
            return await attach(path)

    def tool(fn, description, required, properties):
        return {'tool_id': 'builtin:' + fn.__name__, 'type': 'builtin', 'callable': fn,
                'spec': {'name': fn.__name__, 'description': description, 'parameters': {
                    'type': 'object', 'required': required, 'properties': properties}}}

    return {'generate_video': tool(generate_video, f'Generate a new five-second 16:9 clip from text using {model}. '
               'Link the returned video_url. Does not accept existing footage.', ['prompt'], {'prompt': {'type': 'string'}}),
            'edit_video': tool(edit_video, 'Edit the actual footage of a previous video in this chat. Use the file_id '
               'from its /api/v1/files/{file_id}/content link. Link the new video_url. For unsupported changes, explain '
               'the limitation before offering a new generation.', ['file_id'], {'file_id': {'type': 'string'},
               'effect': {'type': 'string', 'enum': list(FILTERS)}, 'start': {'type': 'number', 'description': 'Seconds to skip'},
               'duration': {'type': 'number', 'description': 'Seconds to keep, default 5'}, 'mute': {'type': 'boolean'}})}
