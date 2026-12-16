import unittest
import os
import tempfile
import shutil
import asyncio
import json
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo
import sys
from types import SimpleNamespace
from unittest.mock import patch
from app.models.database import KickDB
from app.archive.base import ArchiveResult, PermanentArchiveError
try:
    from app.archive.telegram import StreamInputFile
except ImportError:
    StreamInputFile = None
from app.archive.telegram_mtproto import TelegramMTProtoUploader, _AsyncByteReader, _close_client
from telethon import types
from app.downloaders.ytdlp import YtDlpStream, build_stream_command
from app import downloader
from app.core import scanner
from app.core.active_hours import within_active_hours

class TestKickDB(unittest.TestCase):
    def setUp(self):
        """Create a temporary directory and database for testing."""
        self.test_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.test_dir, "test_kickarr.db")
        self.db = KickDB(self.db_path)

    def tearDown(self):
        """Clean up the temporary directory."""
        self.db.close()
        shutil.rmtree(self.test_dir)

    def test_add_and_get_vod(self):
        """Test adding a VOD and retrieving it."""
        self.db.add_vod("v123", "streamer1", "Title 1", "http://url")
        vods = self.db.get_pending_vods()
        
        self.assertEqual(len(vods), 1)
        self.assertEqual(vods[0]['id'], "v123")
        self.assertEqual(vods[0]['status'], "pending")

    def test_get_next_task_fifo(self):
        """Test that tasks are retrieved in First-In-First-Out order."""
        self.db.add_vod("v1", "s1", "Oldest", "u1")
        self.db.add_vod("v2", "s1", "Newest", "u2")
        
        task = self.db.get_next_task()
        self.assertIsNotNone(task)
        self.assertEqual(task['id'], "v1") # Should be v1 (oldest)

    def test_archive_reference_and_retry_state(self):
        self.db.add_vod("v1", "s1", "t1", "u1")
        self.db.increment_attempts("v1")
        self.db.save_archive_result("v1", ArchiveResult(
            backend="telegram",
            remote_id="file-123",
            message_id="42",
            chat_id="-100123",
            message_url="https://t.me/c/123/42",
        ))

        archives = self.db.get_archives("v1")
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0]["remote_id"], "file-123")
        self.db.save_archive_segment("v1", "telegram_mtproto", 0, ArchiveResult(
            backend="telegram_mtproto",
            remote_id='{"chat_id":"-100123","message_id":"44"}',
            message_id="44",
            chat_id="-100123",
            metadata={"size_bytes": 2048},
        ))
        segments = self.db.get_archive_segments("v1", "telegram_mtproto")
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]["segment_index"], 0)
        self.assertEqual(self.db.record_failure("v1", "temporary", 3), "pending")
        self.db.increment_attempts("v1")
        self.assertEqual(self.db.record_failure("v1", "temporary", 3), "pending")
        self.db.increment_attempts("v1")
        self.assertEqual(self.db.record_failure("v1", "temporary", 3), "failed")
        self.assertTrue(self.db.requeue_failed("v1"))
        self.assertEqual(self.db.get_next_task()["id"], "v1")

    def test_update_status(self):
        """Test status updates flow."""
        self.db.add_vod("v1", "s1", "t1", "u1")
        
        # Move to downloading
        self.db.update_status("v1", "downloading")
        
        # Should no longer be pending
        pending = self.db.get_pending_vods()
        self.assertEqual(len(pending), 0)
        
        # Verify status in DB
        cursor = self.db.conn.execute("SELECT status FROM vods WHERE id = 'v1'")
        row = cursor.fetchone()
        self.assertEqual(row['status'], "downloading")

class TestActiveHours(unittest.TestCase):
    def test_disabled_window_allows_all_times(self):
        self.assertTrue(within_active_hours({}, datetime(2026, 12, 16, 2, 0)))

    def test_overnight_window_boundaries_and_timezone(self):
        config = {"archive": {"active_hours": {
            "enabled": True,
            "start": "22:00",
            "end": "06:00",
            "timezone": "Europe/Istanbul",
        }}}
        early = datetime(2026, 12, 16, 23, 0, tzinfo=ZoneInfo("Europe/Istanbul"))
        late = datetime(2026, 12, 16, 5, 0, tzinfo=ZoneInfo("Europe/Istanbul"))
        excluded = datetime(2026, 12, 16, 12, 0, tzinfo=ZoneInfo("Europe/Istanbul"))
        self.assertTrue(within_active_hours(config, early))
        self.assertTrue(within_active_hours(config, late))
        self.assertFalse(within_active_hours(config, excluded))

    def test_equal_window_means_all_day(self):
        config = {"archive": {"active_hours": {
            "enabled": True, "start": "09:00", "end": "09:00", "timezone": "UTC",
        }}}
        self.assertTrue(within_active_hours(config, datetime(2026, 12, 16, 0, 0)))


class TestKickScannerDiscovery(unittest.TestCase):
    def test_scanner_respects_active_hours(self):
        config = {"archive": {"active_hours": {"enabled": True}}}
        with patch.object(scanner, "within_active_hours", return_value=False), \
                patch.object(scanner, "KickAPI") as api:
            scanner.sync_all(["jahrein"], db_path="ignored.db", config=config)
        api.assert_not_called()

    def test_scanner_uses_vod_uuid_when_kick_api_omits_source(self):
        test_dir = tempfile.mkdtemp()
        try:
            db_path = os.path.join(test_dir, "discovery.db")
            videos = [
                SimpleNamespace(id=1, title="Direct source", stream="https://cdn.example/vod.m3u8", uuid="uuid-1"),
                SimpleNamespace(id=2, title="Page fallback", stream=None, uuid="uuid-2"),
                SimpleNamespace(id=3, title="No URL", stream=None, uuid=None),
            ]

            class FakeKickAPI:
                def channel(self, slug):
                    return SimpleNamespace(id=123, videos=videos)

            with patch.object(scanner, "KickAPI", FakeKickAPI):
                scanner.sync_all(["jahrein"], db_path)

            with KickDB(db_path) as db:
                rows = db.conn.execute("SELECT id, url FROM vods ORDER BY id").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["url"], "https://cdn.example/vod.m3u8")
            self.assertEqual(rows[1]["url"], "https://kick.com/jahrein/videos/uuid-2")
        finally:
            shutil.rmtree(test_dir)


class TestArchivePipeline(unittest.TestCase):
    def test_disk_download_uses_configured_paths_and_unique_vod_name(self):
        test_dir = tempfile.mkdtemp()
        try:
            download_root = os.path.join(test_dir, "archive")
            temp_root = os.path.join(test_dir, "scratch")
            vod = {"id": "kick-1", "streamer": "streamer", "title": "Title", "url": "vod-url"}
            config = {
                "archive": {
                    "download_path": download_root,
                    "temp_path": temp_root,
                },
            }

            def fake_download(command, **kwargs):
                template = command[command.index("-o") + 1]
                output_path = template.replace("%(upload_date)s", "20260101")
                output_path = output_path.replace("%(title)s", "Title")
                output_path = output_path.replace("%(id)s", "kick-1")
                output_path = output_path.replace("%(ext)s", "mp4")
                os.makedirs(os.path.dirname(output_path), exist_ok=True)
                with open(output_path, "wb") as vod_file:
                    vod_file.write(b"vod data")
                return SimpleNamespace(stdout=output_path)

            with patch.object(downloader.subprocess, "run", side_effect=fake_download):
                result = downloader._download_to_disk(vod, config)

            self.assertTrue(result.startswith(os.path.abspath(download_root)))
            self.assertIn("kick-1", os.path.basename(result))
            self.assertTrue(os.path.isfile(result))
            self.assertFalse(os.path.exists(os.path.join(temp_root, "streamer", "kick-1")))
        finally:
            shutil.rmtree(test_dir)

    def test_inactive_hours_skip_only_starting_a_new_task(self):
        config = {"database": {"path": "should-not-be-opened.db"}}
        with patch.object(downloader, "within_active_hours", return_value=False), \
                patch.object(downloader, "KickDB") as db:
            downloader.process_queue(config)
        db.assert_not_called()

    def test_permanent_stream_failure_does_not_download_or_retry(self):
        test_dir = tempfile.mkdtemp()
        try:
            db_path = os.path.join(test_dir, "permanent.db")
            with KickDB(db_path) as db:
                db.add_vod("v-large", "streamer", "Large", "vod-url")

            class FakeSource:
                async def close(self):
                    return None

            class FakeBackend:
                name = "fake_stream"

                def upload_stream(self, source, vod):
                    raise PermanentArchiveError("VOD exceeds Telegram part limit")

            config = {
                "database": {"path": db_path},
                "archive": {
                    "transfer_mode": "stream",
                    "fallback_to_disk": True,
                    "max_task_attempts": 5,
                },
            }
            with patch.object(downloader, "create_backends", return_value=[(FakeBackend(), True)]), \
                    patch.object(downloader, "start_stream", return_value=FakeSource()), \
                    patch.object(downloader, "_download_to_disk") as disk_download:
                with self.assertLogs(downloader.logger, level="ERROR"):
                    downloader.process_queue(config)

            disk_download.assert_not_called()
            with KickDB(db_path) as db:
                vod = db.get_history()[0]
                self.assertEqual(vod["status"], "failed")
                self.assertEqual(vod["attempts"], 1)
        finally:
            shutil.rmtree(test_dir)

    def test_queue_download_upload_and_persist_reference(self):
        test_dir = tempfile.mkdtemp()
        try:
            db_path = os.path.join(test_dir, "pipeline.db")
            file_path = os.path.join(test_dir, "vod.ts")
            with open(file_path, "wb") as vod_file:
                vod_file.write(b"test vod data")
            with KickDB(db_path) as db:
                db.add_vod("v-pipeline", "streamer", "Title", "https://example.invalid/vod")

            class FakeBackend:
                name = "fake"

                def upload(self, path, vod):
                    self.assert_file = os.path.isfile(path)
                    return ArchiveResult(backend=self.name, remote_id="remote-1")

            backend = FakeBackend()
            config = {
                "database": {"path": db_path},
                "archive": {"transfer_mode": "download_then_upload", "keep_local": True},
            }
            with patch.object(downloader, "create_backends", return_value=[(backend, True)]), \
                    patch.object(downloader, "_download_to_disk", return_value=file_path):
                downloader.process_queue(config)

            with KickDB(db_path) as db:
                vod = db.get_history()[0]
                archives = db.get_archives("v-pipeline")
                self.assertEqual(vod["status"], "completed")
                self.assertEqual(vod["local_path"], file_path)
                self.assertEqual(len(archives), 1)
                self.assertEqual(archives[0]["remote_id"], "remote-1")
        finally:
            shutil.rmtree(test_dir)


class TestYtDlpStreaming(unittest.TestCase):
    def test_mtproto_restore_concatenates_manifest_segments(self):
        test_dir = tempfile.mkdtemp()
        try:
            config = {
                "telegram": {
                    "token_env": "TEST_BOT_TOKEN",
                    "api_id_env": "TEST_API_ID",
                    "api_hash_env": "TEST_API_HASH",
                    "chat_id": "@destination",
                    "session_path": os.path.join(test_dir, "session"),
                },
            }
            with patch.dict(os.environ, {
                "TEST_BOT_TOKEN": "test-token",
                "TEST_API_ID": "12345",
                "TEST_API_HASH": "test-hash",
            }):
                uploader = TelegramMTProtoUploader(config)

            class FakeClient:
                async def start(self, bot_token):
                    return None

                async def get_entity(self, chat_id):
                    return chat_id

                async def get_messages(self, chat, ids):
                    return SimpleNamespace(id=ids, media=object())

                async def download_media(self, message, file):
                    file.write({1: b"first-", 2: b"second"}[message.id])
                    return file

                def disconnect(self):
                    return None

            uploader._create_client = FakeClient
            manifest = json.dumps({"version": 1, "segments": [
                {"chat_id": "-1001", "message_id": "1", "size_bytes": 6},
                {"chat_id": "-1001", "message_id": "2", "size_bytes": 6},
            ]})
            destination = os.path.join(test_dir, "restored.ts")
            result = uploader.download(manifest, destination)
            self.assertEqual(result, destination)
            with open(destination, "rb") as restored:
                self.assertEqual(restored.read(), b"first-second")
        finally:
            shutil.rmtree(test_dir)

    def test_mtproto_cleanup_handles_client_that_never_connected(self):
        class UnconnectedClient:
            def disconnect(self):
                return None

        asyncio.run(_close_client(UnconnectedClient()))

    def test_mtproto_splits_long_vod_into_restorable_telegram_documents(self):
        payload = b"z" * 2500
        test_dir = tempfile.mkdtemp()
        try:
            config = {
                "telegram": {
                    "token_env": "TEST_BOT_TOKEN",
                    "api_id_env": "TEST_API_ID",
                    "api_hash_env": "TEST_API_HASH",
                    "chat_id": "@destination",
                    "session_path": os.path.join(test_dir, "session"),
                    "upload_part_bytes": 1024,
                    "max_file_parts": 2,
                    "source_read_bytes": 3072,
                },
            }
            with patch.dict(os.environ, {
                "TEST_BOT_TOKEN": "test-token",
                "TEST_API_ID": "12345",
                "TEST_API_HASH": "test-hash",
            }):
                uploader = TelegramMTProtoUploader(config)

            class Source:
                filename = "stream.ts"

                async def chunks(self):
                    yield payload

            class FakeClient:
                def __init__(self):
                    self.parts = []
                    self.messages = []

                async def start(self, bot_token):
                    return None

                async def get_entity(self, chat_id):
                    return SimpleNamespace(username="archive_channel", broadcast=False)

                async def get_me(self):
                    return SimpleNamespace(id=1)

                async def get_permissions(self, chat, user):
                    return None

                async def __call__(self, request):
                    self.parts.append(request)
                    return True

                async def send_file(self, chat, uploaded, caption, force_document):
                    self.messages.append((uploaded, caption, force_document))
                    number = len(self.messages)
                    return SimpleNamespace(
                        id=number,
                        peer_id=types.PeerChannel(channel_id=123),
                        media=SimpleNamespace(document=SimpleNamespace(id=100 + number)),
                    )

                def disconnect(self):
                    return None

            fake_client = FakeClient()
            uploader._create_client = lambda: fake_client
            saved_segments = []

            async def perform_upload():
                return await uploader._upload_source(
                    Source(),
                    {"id": "kick-large", "streamer": "streamer", "title": "Long VOD"},
                    on_segment=lambda index, result: saved_segments.append((index, result)),
                )

            result = asyncio.run(perform_upload())
            manifest = json.loads(result.remote_id)
            self.assertEqual(len(manifest["segments"]), 2)
            self.assertEqual([item["size_bytes"] for item in manifest["segments"]], [2048, 452])
            self.assertEqual([item[0] for item in saved_segments], [0, 1])
            self.assertEqual([item[0].parts for item in fake_client.messages], [2, 1])
            self.assertEqual([request.file_total_parts for request in fake_client.parts], [-1, 2, 1])
            self.assertIn("part 002", fake_client.messages[1][1])

            first_result = saved_segments[0][1]
            checkpoint = {
                "segment_index": 0,
                "remote_id": first_result.remote_id,
                "message_id": first_result.message_id,
                "chat_id": first_result.chat_id,
                "message_url": first_result.message_url,
                "metadata": json.dumps(first_result.metadata),
            }
            resumed_client = FakeClient()
            uploader._create_client = lambda: resumed_client

            async def resume_upload():
                return await uploader._upload_source(
                    Source(),
                    {"id": "kick-large", "streamer": "streamer", "title": "Long VOD"},
                    completed_segments=[checkpoint],
                )

            resumed = asyncio.run(resume_upload())
            resumed_manifest = json.loads(resumed.remote_id)
            self.assertEqual(len(resumed_manifest["segments"]), 2)
            self.assertEqual(len(resumed_client.messages), 1)
            self.assertEqual([len(request.bytes) for request in resumed_client.parts], [452])
        finally:
            shutil.rmtree(test_dir)

    def test_mtproto_upload_stream_finalizes_known_part_count_without_empty_part(self):
        payload = b"x" * 2500

        class Source:
            async def chunks(self):
                yield payload[:500]
                yield payload[500:1100]
                yield payload[1100:]

        class FakeClient:
            def __init__(self):
                self.requests = []

            async def __call__(self, request):
                self.requests.append(request)
                return True

        config = {
            "telegram": {
                "token_env": "TEST_BOT_TOKEN",
                "api_id_env": "TEST_API_ID",
                "api_hash_env": "TEST_API_HASH",
                "chat_id": "@test_channel",
                "upload_part_bytes": 1024,
                "max_file_parts": 8,
            },
        }
        with patch.dict(os.environ, {
            "TEST_BOT_TOKEN": "test-token",
            "TEST_API_ID": "12345",
            "TEST_API_HASH": "test-hash",
        }):
            uploader = TelegramMTProtoUploader(config)
        client = FakeClient()

        async def upload_parts():
            reader = _AsyncByteReader(Source().chunks())
            return await uploader._upload_segment_parts(client, 123, reader, "v-test")

        total_bytes, total_parts, full_segment = asyncio.run(upload_parts())
        requests = sorted(client.requests, key=lambda request: request.file_part)
        self.assertEqual((total_bytes, total_parts, full_segment), (2500, 3, False))
        self.assertEqual([request.file_total_parts for request in requests], [-1, -1, 3])
        self.assertEqual(b"".join(request.bytes for request in requests), payload)
        self.assertEqual([len(request.bytes) for request in requests], [1024, 1024, 452])

    @unittest.skipIf(StreamInputFile is None, "Optional aiogram adapter is not installed")
    def test_aiogram_input_file_yields_stream_chunks(self):
        class Source:
            filename = "vod.ts"
            chunk_size = 4

            async def chunks(self):
                yield b"part-one"
                yield b"part-two"

        input_file = StreamInputFile(Source())

        async def collect():
            return b"".join([chunk async for chunk in input_file.read(None)])

        self.assertEqual(asyncio.run(collect()), b"part-onepart-two")

    def test_pipe_format_requires_audio_and_writes_stdout(self):
        command = build_stream_command("https://example.invalid/vod", {"quality": {"max_height": 720}})
        self.assertEqual(command[command.index("-o") + 1], "-")
        format_selector = command[command.index("-f") + 1]
        self.assertIn("height<=720", format_selector)
        self.assertIn("acodec!=none", format_selector)

    def test_pipe_reads_in_chunks_and_checks_process(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'vod-bytes')"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        stream = YtDlpStream(process, "vod.ts", chunk_size=3)

        async def collect():
            return b"".join([chunk async for chunk in stream.chunks()])

        try:
            self.assertEqual(asyncio.run(collect()), b"vod-bytes")
        finally:
            asyncio.run(stream.close())


if __name__ == "__main__":
    unittest.main()