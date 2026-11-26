"""Expire stored video bytes while keeping the file and chat message records."""
import asyncio
import logging
import os
import time

from azure.core.exceptions import ResourceNotFoundError
from sqlalchemy import and_, func, select, update

from open_webui.internal.db import get_async_db_context
from open_webui.models.chats import Chat
from open_webui.models.files import File
from open_webui.storage.provider import LocalStorageProvider, Storage

log = logging.getLogger(__name__)
chat_id = File.data['agrochat_video_chat'].as_string()
enrolled = File.data['agrochat_video_since'].as_integer()
lock = asyncio.Lock()


def retention_hours():
    hours = int(os.getenv('AGROCHAT_VIDEO_RETENTION_HOURS', '24'))
    if hours < 1:
        raise ValueError('AGROCHAT_VIDEO_RETENTION_HOURS must be at least 1')
    return hours


async def status(file_id, owner):
    async with get_async_db_context() as db:
        row = (await db.execute(select(File.filename, File.data['agrochat_video_expired'].as_integer())
               .where(File.id == file_id, File.user_id == owner, chat_id.is_not(None)))).first()
        return {'name': row[0], 'expired': bool(row[1]), 'hours': retention_hours()} if row else None


async def touch(file_id):
    # Called only after the native authenticated file route accepts a media request.
    async with lock, get_async_db_context() as db:
        owner = (await db.execute(select(File.user_id, chat_id).where(File.id == file_id,
                                  chat_id.is_not(None), File.path.is_not(None)))).first()
        if owner:
            await db.execute(update(File).where(File.user_id == owner[0], chat_id == owner[1],
                             File.path.is_not(None)).values(updated_at=int(time.time())))
            await db.commit()


async def expire(now, hours):
    cutoff = now - hours * 3600
    # On first rollout give already generated files a full window. Unmarked uploads
    # (including ordinary user-uploaded MP4s) never participate in this policy.
    async with get_async_db_context() as db:
        for file in (await db.scalars(select(File).where(chat_id.is_not(None), enrolled.is_(None),
                                                        File.path.is_not(None)))).all():
            file.data = {**file.data, 'agrochat_video_since': now}
        await db.commit()

    eligible = (select(File).outerjoin(Chat, and_(Chat.id == chat_id, Chat.user_id == File.user_id))
                .where(File.path.is_not(None), chat_id.is_not(None), enrolled <= cutoff,
                       File.updated_at <= cutoff, func.coalesce(Chat.updated_at, 0) <= cutoff))
    async with get_async_db_context() as db:
        candidates = (await db.scalars(eligible.with_only_columns(File.id))).all()
    for file_id in candidates:
        try:
            async with lock, get_async_db_context() as db:
                # A message or a download since the scan may have reset this chat's clock.
                file = await db.scalar(eligible.where(File.id == file_id).with_for_update(of=File))
                if file is None:
                    continue
                try:
                    await asyncio.to_thread(Storage.delete_file, file.path)
                except RuntimeError as exc:
                    # Recover if Azure deleted the blob but the DB commit was interrupted.
                    if not isinstance(exc.__cause__, ResourceNotFoundError):
                        raise
                    await asyncio.to_thread(LocalStorageProvider.delete_file, file.path)
                file.path = None
                file.data = {**file.data, 'agrochat_video_expired': now}
                file.meta = {**file.meta, 'size': 0}
                await db.commit()
        except Exception:
            log.exception('Video cleanup failed for %s; will retry next sweep', file_id)


async def scheduler(hours):
    while True:
        try:
            await expire(int(time.time()), hours)
        except Exception:
            log.exception('Video cleanup unavailable; will retry next sweep')
        await asyncio.sleep(3600)
