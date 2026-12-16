"""Telegram Bot API archive adapter, isolated from the downloader."""
import asyncio
import logging
import os
import tempfile
from typing import Any, Dict

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import FSInputFile, InputFile


class StreamInputFile(InputFile):
    """Feed yt-dlp stdout to aiogram without buffering the VOD in memory."""

    def __init__(self, source: Any):
        super().__init__(filename=source.filename, chunk_size=source.chunk_size)
        self.source = source

    async def read(self, bot: Bot):
        async for chunk in self.source.chunks():
            yield chunk

from app.archive.base import ArchiveResult

logger = logging.getLogger(__name__)


class TelegramUploader:
    name = "telegram"

    def __init__(self, config: Dict[str, Any], entry: Dict[str, Any] = None):
        self.config = config
        entry = entry or {}
        self.name = entry.get("name", self.name)
        self.settings = dict(config.get("telegram", {}))
        self.settings.update(config.get("telegram_bot_api", {}))
        self.settings.update(entry.get("settings", {}))
        token_env = self.settings.get("token_env", "TELEGRAM_BOT_TOKEN")
        self.token = os.environ.get(token_env)
        self.chat_id = self.settings.get("chat_id")
        if not self.token:
            raise ValueError("Telegram bot token is missing; set the %s environment variable" % token_env)
        if self.chat_id is None or self.chat_id == "":
            raise ValueError("telegram.chat_id must be configured")

    def _create_bot(self) -> Bot:
        api_base = self.settings.get("api_base_url")
        timeout = int(self.settings.get("timeout_seconds", 3600))
        api = None
        if api_base:
            api = TelegramAPIServer.from_base(
                api_base.rstrip("/"),
                is_local=bool(self.settings.get("local_bot_api_server", False)),
            )
        session = AiohttpSession(timeout=timeout) if api is None else AiohttpSession(api=api, timeout=timeout)
        return Bot(token=self.token, session=session)

    async def _upload(self, file_path: str, vod: Dict[str, Any]) -> ArchiveResult:
        bot = self._create_bot()
        retries = max(1, int(self.settings.get("max_retries", 4)))
        retry_after_limit = max(0, int(self.settings.get("max_retry_after_seconds", 300)))
        caption = "%s — %s" % (vod.get("streamer", "Kick"), vod.get("title", "VOD"))
        caption = caption[:1024]
        try:
            for attempt in range(1, retries + 1):
                try:
                    with open(file_path, "rb"):
                        pass
                    message = await bot.send_document(
                        chat_id=self.chat_id,
                        document=FSInputFile(
                            file_path,
                            filename=os.path.basename(file_path),
                            chunk_size=int(self.settings.get("upload_chunk_bytes", 1024 * 1024)),
                        ),
                        caption=caption,
                        request_timeout=int(self.settings.get("timeout_seconds", 3600)),
                    )
                    document = message.document
                    remote_id = document.file_id if document else None
                    return ArchiveResult(
                        backend=self.name,
                        remote_id=remote_id,
                        message_id=str(message.message_id),
                        chat_id=str(message.chat.id),
                        message_url=self._message_url(message.chat, message.message_id),
                        metadata={"file_unique_id": document.file_unique_id if document else None},
                    )
                except TelegramRetryAfter as exc:
                    delay = int(exc.retry_after)
                    if attempt >= retries or delay > retry_after_limit:
                        raise
                    logger.warning("Telegram rate limited upload; retrying in %s seconds", delay)
                    await asyncio.sleep(delay)
                except (TelegramNetworkError, TelegramServerError):
                    if attempt >= retries:
                        raise
                    delay = min(2 ** (attempt - 1), 30)
                    logger.warning("Telegram upload failed transiently; retry %s/%s in %s seconds", attempt, retries, delay)
                    await asyncio.sleep(delay)
        finally:
            await bot.session.close()
        raise RuntimeError("Telegram upload did not complete")

    async def _upload_stream(self, source: Any, vod: Dict[str, Any]) -> ArchiveResult:
        bot = self._create_bot()
        caption = "%s — %s" % (vod.get("streamer", "Kick"), vod.get("title", "VOD"))
        try:
            message = await bot.send_document(
                chat_id=self.chat_id,
                document=StreamInputFile(source),
                caption=caption[:1024],
                request_timeout=int(self.settings.get("timeout_seconds", 3600)),
            )
            document = message.document
            return ArchiveResult(
                backend=self.name,
                remote_id=document.file_id if document else None,
                message_id=str(message.message_id),
                chat_id=str(message.chat.id),
                message_url=self._message_url(message.chat, message.message_id),
                metadata={"file_unique_id": document.file_unique_id if document else None},
            )
        finally:
            await bot.session.close()

    async def _download(self, remote_id: str, destination: str) -> str:
        bot = self._create_bot()
        temporary_path = None
        try:
            remote_file = await bot.get_file(remote_id)
            if not remote_file.file_path:
                raise RuntimeError("Telegram did not return a downloadable file path")
            destination = os.path.abspath(os.path.expanduser(destination))
            parent = os.path.dirname(destination)
            os.makedirs(parent, exist_ok=True)
            descriptor, temporary_path = tempfile.mkstemp(prefix=".kickarr-restore-", dir=parent)
            os.close(descriptor)
            await bot.download_file(
                remote_file.file_path,
                destination=temporary_path,
                timeout=int(self.settings.get("timeout_seconds", 3600)),
            )
            if os.path.getsize(temporary_path) <= 0:
                raise RuntimeError("Telegram returned an empty file")
            os.replace(temporary_path, destination)
            temporary_path = None
            return destination
        finally:
            try:
                if temporary_path and os.path.exists(temporary_path):
                    os.remove(temporary_path)
            finally:
                await bot.session.close()

    @staticmethod
    def _message_url(chat: Any, message_id: int) -> str:
        username = getattr(chat, "username", None)
        if username:
            return "https://t.me/%s/%s" % (username, message_id)
        chat_id = str(getattr(chat, "id", ""))
        if chat_id.startswith("-100"):
            return "https://t.me/c/%s/%s" % (chat_id[4:], message_id)
        return ""

    def upload(self, file_path: str, vod: Dict[str, Any]) -> ArchiveResult:
        """Upload a downloaded file. Designed to run in the scheduler worker thread."""
        return asyncio.run(self._upload(file_path, vod))

    def upload_stream(self, source: Any, vod: Dict[str, Any]) -> ArchiveResult:
        """Upload a one-shot byte stream; the caller owns its lifecycle."""
        try:
            return asyncio.run(self._upload_stream(source, vod))
        finally:
            asyncio.run(source.close())

    def download(self, remote_id: str, destination: str) -> str:
        """Restore a Telegram file by its persisted Telegram file_id."""
        return asyncio.run(self._download(remote_id, destination))
