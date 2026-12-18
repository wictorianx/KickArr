"""Low-memory Telegram upload adapter using streamed MTProto file parts.

Each Telegram document is limited to a configurable number of MTProto parts.
Longer VODs are archived as numbered documents and can be restored by
concatenating those documents in order. No complete VOD is staged locally.
"""
import asyncio
import inspect
import json
import logging
import os
import tempfile
from typing import Any, Dict, List, Optional

from telethon import TelegramClient, functions, helpers, types, utils
from telethon.errors import (
    ChatAdminRequiredError,
    FilePartEmptyError,
    FilePartInvalidError,
    FilePartLengthInvalidError,
    FilePartSizeChangedError,
    FilePartSizeInvalidError,
    FilePartTooBigError,
    FilePartsInvalidError,
    UserNotParticipantError,
)

from app.archive.base import ArchiveResult, PermanentArchiveError

logger = logging.getLogger(__name__)

PERMANENT_PART_ERRORS = (
    FilePartEmptyError,
    FilePartInvalidError,
    FilePartLengthInvalidError,
    FilePartSizeChangedError,
    FilePartSizeInvalidError,
    FilePartTooBigError,
    FilePartsInvalidError,
)


async def _close_client(client: TelegramClient) -> None:
    """Telethon returns no awaitable if disconnecting an unconnected client."""
    result = client.disconnect()
    if inspect.isawaitable(result):
        await result


class _AsyncByteReader:
    """Bounded buffer over an async byte source, with exact-size reads."""

    def __init__(self, chunks):
        self._chunks = chunks.__aiter__()
        self._buffer = bytearray()
        self._eof = False

    async def read(self, size: int) -> bytes:
        while len(self._buffer) < size and not self._eof:
            try:
                chunk = await self._chunks.__anext__()
            except StopAsyncIteration:
                self._eof = True
                break
            if chunk:
                self._buffer.extend(chunk)
        if not self._buffer:
            return b""
        count = min(size, len(self._buffer))
        result = bytes(self._buffer[:count])
        del self._buffer[:count]
        return result

    async def discard(self, size: int) -> None:
        while size > 0:
            chunk = await self.read(min(size, 1024 * 1024))
            if not chunk:
                raise PermanentArchiveError("VOD source ended before a saved Telegram segment")
            size -= len(chunk)


class _PathSource:
    """Read an existing file in bounded chunks for disk-mode uploads."""

    def __init__(self, path: str, chunk_size: int):
        self.path = path
        self.filename = os.path.basename(path)
        self.chunk_size = chunk_size

    async def chunks(self):
        loop = asyncio.get_running_loop()
        with open(self.path, "rb") as source:
            while True:
                chunk = await loop.run_in_executor(None, source.read, self.chunk_size)
                if not chunk:
                    break
                yield chunk


class TelegramMTProtoUploader:
    """Bot-authenticated MTProto adapter with bounded-memory streaming uploads."""

    name = "telegram_mtproto"
    supports_segment_resume = True

    def __init__(self, config: Dict[str, Any], entry: Optional[Dict[str, Any]] = None):
        entry = entry or {}
        self.name = entry.get("name", self.name)
        self.settings = dict(config.get("telegram", {}))
        self.settings.update(entry.get("settings", {}))

        token_env = self.settings.get("token_env", "TELEGRAM_BOT_TOKEN")
        api_id_env = self.settings.get("api_id_env", "TELEGRAM_API_ID")
        api_hash_env = self.settings.get("api_hash_env", "TELEGRAM_API_HASH")
        self.token = os.environ.get(token_env)
        self.api_hash = os.environ.get(api_hash_env)
        try:
            self.api_id = int(os.environ.get(api_id_env, ""))
        except ValueError:
            self.api_id = 0
        self.chat_id = self.settings.get("chat_id")

        if not self.token:
            raise ValueError("Set the bot token in environment variable %s" % token_env)
        if self.api_id <= 0 or not self.api_hash:
            raise ValueError("Set Telegram API ID and hash in %s and %s" % (api_id_env, api_hash_env))
        if self.chat_id is None or self.chat_id == "":
            raise ValueError("telegram.chat_id must be configured")

        self._config = config
        self._entry = entry or {}
        self._build_settings()
        self.part_size = int(self.settings.get("upload_part_bytes", 512 * 1024))
        if self.part_size < 1024 or self.part_size > 512 * 1024 or (512 * 1024) % self.part_size:
            raise ValueError("telegram.upload_part_bytes must divide 512 KiB evenly")
        self.max_parts = max(1, int(self.settings.get("max_file_parts", 4000)))
        self.in_flight_parts = max(1, int(self.settings.get("in_flight_parts", 2)))
        self.concurrent_clients = max(1, int(self.settings.get("concurrent_clients", 1)))
        self.part_retries = max(1, int(self.settings.get("part_retries", 3)))
        self.source_read_bytes = max(1024, int(self.settings.get(
            "stream_read_bytes", self.settings.get("source_read_bytes", 1024 * 1024)
        )))
        self.session_path = os.path.abspath(os.path.expanduser(
            self.settings.get("session_path", "data/telegram_mtproto")
        ))
        session_dir = os.path.dirname(self.session_path)
        if session_dir:
            os.makedirs(session_dir, exist_ok=True)

    def _build_settings(self) -> None:
        """Merge live config with backend entry settings."""
        self.settings = dict(self._config.get("telegram", {}))
        self.settings.update(self._entry.get("settings", {}))

    def reload_settings(self) -> None:
        """Re-read settings from the live config (for SIGHUP hot-reload)."""
        self._build_settings()
        self.in_flight_parts = max(1, int(self.settings.get("in_flight_parts", 2)))
        self.part_retries = max(1, int(self.settings.get("part_retries", 3)))
        logger.info("Reloaded uploader settings: in_flight_parts=%s", self.in_flight_parts)

    @property
    def segment_size_bytes(self) -> int:
        return self.part_size * self.max_parts

    def _create_client(self) -> TelegramClient:
        return TelegramClient(
            self.session_path,
            self.api_id,
            self.api_hash,
            request_retries=int(self.settings.get("request_retries", 5)),
            connection_retries=int(self.settings.get("connection_retries", 5)),
            retry_delay=int(self.settings.get("retry_delay_seconds", 1)),
            flood_sleep_threshold=int(self.settings.get("flood_sleep_threshold_seconds", 60)),
        )

    async def _resolve_chat(self, client: TelegramClient) -> Any:
        try:
            return await client.get_entity(self.chat_id)
        except (ValueError, TypeError):
            try:
                expected_id = int(self.chat_id)
            except (TypeError, ValueError):
                raise
            async for dialog in client.iter_dialogs():
                if utils.get_peer_id(dialog.entity) == expected_id:
                    return dialog.entity
            raise ValueError("Bot cannot resolve the configured Telegram chat; add it to the channel/group")

    async def _verify_send_rights(self, client: TelegramClient, chat: Any) -> Any:
        me = await client.get_me()
        try:
            permissions = await client.get_permissions(chat, me)
        except UserNotParticipantError as exc:
            raise PermanentArchiveError("The bot is not a member of the configured Telegram destination") from exc
        except ChatAdminRequiredError as exc:
            if getattr(chat, "broadcast", False):
                raise PermanentArchiveError("The bot must be a channel admin with post rights") from exc
            # Some basic member checks are admin-only in supergroups; let the
            # actual send validate permissions rather than blocking valid members.
            logger.debug("Could not inspect group permissions; Telegram will validate the send")
            return me
        if permissions and (permissions.is_banned or permissions.has_left):
            raise PermanentArchiveError("The bot is restricted or has left the configured Telegram destination")
        if getattr(chat, "broadcast", False) and permissions:
            if not permissions.is_creator and not permissions.post_messages:
                raise PermanentArchiveError("The bot lacks permission to post in this channel")
        return me

    async def _save_part(self, client: TelegramClient, file_id: int, part_index: int,
                         total_parts: int, data: bytes) -> None:
        for attempt in range(1, self.part_retries + 1):
            try:
                saved = await client(functions.upload.SaveBigFilePartRequest(
                    file_id=file_id,
                    file_part=part_index,
                    file_total_parts=total_parts,
                    bytes=data,
                ))
            except PERMANENT_PART_ERRORS as exc:
                raise PermanentArchiveError("Telegram rejected MTProto part %s: %s" % (part_index, exc)) from exc
            if saved:
                return
            if attempt < self.part_retries:
                await asyncio.sleep(min(2 ** (attempt - 1), 10))
        raise RuntimeError("Telegram rejected MTProto upload part %s" % part_index)

    async def _finish_batch(self, batch: List[Any]) -> None:
        if not batch:
            return
        results = await asyncio.gather(*batch, return_exceptions=True)
        batch.clear()
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _upload_segment_parts(self, clients: list, file_id: int,
                                    reader: _AsyncByteReader, vod_id: str):
        """Upload one <=max_parts Telegram document, returning bytes/part count/full.

        Distributes MTProto SaveBigFilePart requests across multiple TelegramClient
        connections (round-robin) so parts upload in parallel over separate TCP
        connections. Each part carries its ``file_part`` index so Telegram reassembles
        them correctly regardless of upload order or connection.
        """
        segment_bytes = 0
        part_index = 0
        buffer = bytearray()
        num_clients = len(clients)
        semaphores = [asyncio.Semaphore(self.in_flight_parts) for _ in range(num_clients)]
        pending: list = []
        last_log_bytes = 0
        rr = 0

        while segment_bytes < self.segment_size_bytes:
            chunk = await reader.read(min(self.source_read_bytes, self.segment_size_bytes - segment_bytes))
            if not chunk:
                break
            buffer.extend(chunk)
            segment_bytes += len(chunk)

            # Hold one part back; it is sent last with the known part count.
            while len(buffer) > self.part_size:
                part = bytes(buffer[:self.part_size])
                del buffer[:self.part_size]
                idx = rr % num_clients
                rr += 1
                client = clients[idx]
                await semaphores[idx].acquire()
                task = asyncio.create_task(
                    self._save_part(client, file_id, part_index, -1, part)
                )
                task.add_done_callback(lambda t, i=idx: semaphores[i].release())
                pending.append(task)
                part_index += 1
                if segment_bytes - last_log_bytes >= 100 * 1024 * 1024:
                    logger.info("Streamed %s MiB of VOD %s to Telegram", segment_bytes // (1024 * 1024), vod_id)
                    last_log_bytes = segment_bytes

        # Wait for all pending parts to complete and surface any errors.
        if pending:
            results = await asyncio.gather(*pending, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result

        if segment_bytes == 0:
            return 0, 0, False
        total_parts = (segment_bytes + self.part_size - 1) // self.part_size
        if total_parts > self.max_parts or not buffer:
            raise PermanentArchiveError("VOD segment exceeds the configured Telegram part limit")
        await self._save_part(clients[0], file_id, part_index, total_parts, bytes(buffer))
        return segment_bytes, total_parts, segment_bytes == self.segment_size_bytes

    async def _send_segment(self, client: TelegramClient, chat: Any, file_id: int,
                            source: Any, vod: Dict[str, Any], segment_index: int,
                            segment_bytes: int, total_parts: int) -> Dict[str, Any]:
        base, extension = os.path.splitext(source.filename)
        filename = source.filename if segment_index == 0 else "%s.part%03d%s" % (
            base, segment_index + 1, extension,
        )
        uploaded = types.InputFileBig(id=file_id, parts=total_parts, name=filename)
        caption = "%s — %s [VOD %s] (part %03d)" % (
            vod.get("streamer", "Kick"),
            vod.get("title", "VOD"),
            vod.get("id", ""),
            segment_index + 1,
        )
        try:
            message = await client.send_file(chat, uploaded, caption=caption[:1024], force_document=True)
        except PERMANENT_PART_ERRORS as exc:
            raise PermanentArchiveError("Telegram rejected VOD segment %s: %s" % (segment_index + 1, exc)) from exc
        chat_id = str(utils.get_peer_id(message.peer_id))
        message_id = str(message.id)
        document = getattr(getattr(message, "media", None), "document", None)
        return {
            "segment_index": segment_index,
            "remote_id": json.dumps({"chat_id": chat_id, "message_id": message_id}),
            "message_id": message_id,
            "chat_id": chat_id,
            "message_url": self._message_url(chat, message.id),
            "size_bytes": segment_bytes,
            "document_id": str(document.id) if document else None,
        }

    @staticmethod
    def _checkpoint_reference(row: Any) -> Dict[str, Any]:
        metadata = row["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata or "{}")
        reference = json.loads(row["remote_id"])
        return {
            "segment_index": int(row["segment_index"]),
            "chat_id": str(row["chat_id"] or reference["chat_id"]),
            "message_id": str(row["message_id"] or reference["message_id"]),
            "message_url": row["message_url"] or "",
            "size_bytes": int((metadata or {}).get("size_bytes", 0)),
            "document_id": (metadata or {}).get("document_id"),
        }

    async def _upload_source(self, source: Any, vod: Dict[str, Any],
                             completed_segments: Optional[List[Any]] = None,
                             on_segment: Any = None) -> ArchiveResult:
        num_clients = self.concurrent_clients
        clients = [self._create_client()]
        for _ in range(1, num_clients):
            from telethon.sessions import StringSession
            clients.append(TelegramClient(
                StringSession(), self.api_id, self.api_hash,
                request_retries=int(self.settings.get("request_retries", 5)),
                connection_retries=int(self.settings.get("connection_retries", 5)),
                retry_delay=int(self.settings.get("retry_delay_seconds", 1)),
                flood_sleep_threshold=int(self.settings.get("flood_sleep_threshold_seconds", 60)),
            ))
        try:
            await asyncio.gather(*[c.start(bot_token=self.token) for c in clients])
            client = clients[0]
            chat = await self._resolve_chat(client)
            await self._verify_send_rights(client, chat)
            reader = _AsyncByteReader(source.chunks())
            references = []
            total_bytes = 0

            for expected_index, row in enumerate(completed_segments or []):
                reference = self._checkpoint_reference(row)
                if reference["segment_index"] != expected_index or reference["size_bytes"] <= 0:
                    raise PermanentArchiveError("Saved Telegram segment checkpoints are incomplete or invalid")
                await reader.discard(reference["size_bytes"])
                references.append(reference)
                total_bytes += reference["size_bytes"]

            segment_index = len(references)
            while True:
                file_id = helpers.generate_random_long()
                segment_bytes, total_parts, full_segment = await self._upload_segment_parts(
                    clients, file_id, reader, vod["id"],
                )
                if segment_bytes == 0:
                    break
                reference = await self._send_segment(
                    client, chat, file_id, source, vod, segment_index, segment_bytes, total_parts,
                )
                references.append(reference)
                total_bytes += segment_bytes
                if on_segment:
                    on_segment(segment_index, ArchiveResult(
                        backend=self.name,
                        remote_id=reference["remote_id"],
                        message_id=reference["message_id"],
                        chat_id=reference["chat_id"],
                        message_url=reference["message_url"],
                        metadata={
                            "size_bytes": segment_bytes,
                            "document_id": reference["document_id"],
                            "segment_index": segment_index,
                        },
                    ))
                segment_index += 1
                if not full_segment:
                    break

            if not references or total_bytes <= 0:
                raise RuntimeError("yt-dlp produced an empty stream")
            manifest = {"version": 1, "segments": references}
            first = references[0]
            return ArchiveResult(
                backend=self.name,
                remote_id=json.dumps(manifest),
                message_id=first["message_id"],
                chat_id=first["chat_id"],
                message_url=first["message_url"],
                metadata={
                    "size_bytes": total_bytes,
                    "segment_count": len(references),
                    "upload_method": "mtproto_stream",
                    "segments": references,
                },
            )
        finally:
            await asyncio.gather(*[_close_client(c) for c in clients], return_exceptions=True)

    async def _download(self, remote_id: str, destination: str) -> str:
        manifest = json.loads(remote_id)
        if "segments" in manifest:
            references = manifest["segments"]
        else:
            # Backward compatibility with single-document manifests.
            references = [manifest]
        destination = os.path.abspath(os.path.expanduser(destination))
        parent = os.path.dirname(destination)
        os.makedirs(parent, exist_ok=True)
        descriptor, temporary_path = tempfile.mkstemp(prefix=".kickarr-restore-", dir=parent)
        os.close(descriptor)

        client = self._create_client()
        try:
            await client.start(bot_token=self.token)
            with open(temporary_path, "wb") as output:
                for reference in references:
                    chat = await self._resolve_stored_chat(client, str(reference["chat_id"]))
                    message = await client.get_messages(chat, ids=int(reference["message_id"]))
                    if not message or not getattr(message, "media", None):
                        raise RuntimeError("Telegram archive segment %s was not found" % reference["message_id"])
                    downloaded = await client.download_media(message, file=output)
                    if downloaded is None:
                        raise RuntimeError("Telegram could not download archive segment %s" % reference["message_id"])
                output.flush()
            expected_size = sum(int(reference.get("size_bytes", 0)) for reference in references)
            if os.path.getsize(temporary_path) <= 0:
                raise RuntimeError("Telegram returned an empty archive")
            if expected_size and os.path.getsize(temporary_path) != expected_size:
                raise RuntimeError("Restored VOD size does not match the saved Telegram manifest")
            os.replace(temporary_path, destination)
            return destination
        finally:
            await _close_client(client)
            if os.path.exists(temporary_path):
                os.remove(temporary_path)

    async def _resolve_stored_chat(self, client: TelegramClient, chat_id: str) -> Any:
        try:
            return await client.get_entity(int(chat_id))
        except (ValueError, TypeError):
            return await self._resolve_chat(client)

    @staticmethod
    def _message_url(chat: Any, message_id: int) -> str:
        username = getattr(chat, "username", None)
        if username:
            return "https://t.me/%s/%s" % (username, message_id)
        marked_id = str(utils.get_peer_id(chat))
        if marked_id.startswith("-100"):
            return "https://t.me/c/%s/%s" % (marked_id[4:], message_id)
        return ""

    def upload_stream(self, source: Any, vod: Dict[str, Any],
                      completed_segments: Optional[List[Any]] = None,
                      on_segment: Any = None) -> ArchiveResult:
        try:
            return asyncio.run(self._upload_source(source, vod, completed_segments, on_segment))
        finally:
            asyncio.run(source.close())

    def upload(self, file_path: str, vod: Dict[str, Any],
               completed_segments: Optional[List[Any]] = None,
               on_segment: Any = None) -> ArchiveResult:
        source = _PathSource(file_path, self.source_read_bytes)
        return asyncio.run(self._upload_source(source, vod, completed_segments, on_segment))

    def download(self, remote_id: str, destination: str) -> str:
        return asyncio.run(self._download(remote_id, destination))
