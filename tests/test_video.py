import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from agrochat import video


class FalQueueTests(unittest.IsolatedAsyncioTestCase):
    async def run_queue(self, model, asset, status='COMPLETED'):
        job = str(uuid4())
        endpoint = f'{video.BASE}/{video.MODELS[model]}'
        result = f'{endpoint}/requests/{job}'
        urls = []

        def respond(request):
            url = str(request.url)
            urls.append(url)
            if url == endpoint + '/text-to-video':
                payload = json.loads(request.content)
                self.assertEqual(payload['model'], model)
                self.assertEqual(payload['duration'], '5' if 'Kling' in model else 5)
                return httpx.Response(200, json={'request_id': job})
            if url == result + '/status':
                states = ['IN_QUEUE', 'IN_PROGRESS', status]
                return httpx.Response(200, json={'status': states[min(urls.count(url), 3) - 1]})
            if url == result:
                return httpx.Response(200, json={'video': {'url': asset}})
            self.assertTrue(url.startswith(video.BASE + '/assets/'))
            return httpx.Response(200, content=b'video content')

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, AZURE_VIDEO_API_KEY='test'), \
                patch.object(httpx, 'AsyncClient', return_value=client), patch.object(video.asyncio, 'sleep', AsyncMock()):
            output = Path(directory) / 'result.mp4'
            progress = AsyncMock()
            await video.generate(model, 'A tractor in a field', output, progress)
            self.assertEqual([call.args[0].split(' · ')[0] for call in progress.await_args_list],
                             ['Queued', 'Generating', 'Downloading'])
            self.assertEqual(output.read_bytes(), b'video content')

    async def test_poll_to_download_for_each_model(self):
        for model in video.MODELS:
            with self.subTest(model=model):
                await self.run_queue(model, video.BASE + '/assets/clip')

    async def test_provider_failure_does_not_fetch_result(self):
        with self.assertRaisesRegex(ValueError, 'could not complete'):
            await self.run_queue('Fal-Kling-V3-Pro', None, status='FAILED')

    async def test_key_never_follows_external_asset(self):
        with self.assertRaisesRegex(ValueError, 'asset location'):
            await self.run_queue('Fal-Kling-V3-Pro', 'https://example.org/clip.mp4')
