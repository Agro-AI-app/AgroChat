"""Exercise real file deletion and metadata preservation in a disposable SQLite DB.

Run with: .venv/bin/python -m tests.check_video_retention
"""
import asyncio
import os
import tempfile
import time
from pathlib import Path


async def check(root):
    from agrochat.config import configure
    configure()
    from agrochat import video_retention as retention
    from open_webui.config import UPLOAD_DIR
    from open_webui.internal.db import get_async_db_context
    from open_webui.models.chats import Chat
    from open_webui.models.files import File

    now = int(time.time())
    old = now - 90000
    files = {'expired': 'idle', 'active': 'recent', 'viewed': 'viewed-chat', 'sibling': 'viewed-chat',
             'legacy': 'idle', 'ordinary': None}
    async with get_async_db_context() as db:
        for chat, stamp in [('idle', old), ('recent', now), ('viewed-chat', old)]:
            db.add(Chat(id=chat, user_id='owner', title=chat, chat={'messages': []}, created_at=old, updated_at=stamp))
        for name, chat in files.items():
            path = Path(UPLOAD_DIR) / (name + '.mp4')
            assert root in path.resolve().parents
            path.write_bytes(b'test-video')
            data = {'agrochat_video_chat': chat} if chat else {}
            if chat and name != 'legacy':
                data['agrochat_video_since'] = old
            db.add(File(id=name, filename=path.name, user_id='owner', path=str(path), data=data,
                        meta={'size': 10}, created_at=old, updated_at=old))
        await db.commit()
    await retention.touch('viewed')
    await retention.expire(now, 24)
    await retention.expire(now, 24)
    for name in files:
        assert (Path(UPLOAD_DIR) / (name + '.mp4')).exists() == (name != 'expired'), name
    assert await retention.status('expired', 'owner') == {'name': 'expired.mp4', 'expired': True, 'hours': 24}
    assert await retention.status('expired', 'another-profile') is None
    async with get_async_db_context() as db:
        assert (await db.get(File, 'expired')).path is None
        assert (await db.get(Chat, 'idle')).chat == {'messages': []}
    print('OK: expired bytes removed; name, chat, active clips, legacy grace, and ordinary upload preserved.')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as data:
        os.environ.update(DATA_DIR=data, DATABASE_URL=f'sqlite:///{data}/webui.db', STORAGE_PROVIDER='local',
                          AGROCHAT_VIDEO_RETENTION_HOURS='24', AZURE_CHAT_API_KEY='test', AZURE_EMBEDDING_API_KEY='test')
        asyncio.run(check(Path(data)))
