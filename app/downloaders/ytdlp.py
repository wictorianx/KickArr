"""yt-dlp commands and bounded-memory stdout streaming."""
import asyncio
import logging
import os
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class YtDlpStream:
    """A one-shot, bounded-memory stream backed by a yt-dlp subprocess."""

    def __init__(self, process: subprocess.Popen, filename: str, chunk_size: int = 1024 * 1024):
        self.process = process
        self.filename = filename
        self.chunk_size = chunk_size
        self._stderr_chunks: list = []
        self._stderr_thread: threading.Thread | None = None
        if process.stderr is not None:
            self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
            self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        """Read yt-dlp stderr in a background thread so the pipe never blocks."""
        assert self.process.stderr is not None
        while True:
            chunk = self.process.stderr.read(4096)
            if not chunk:
                break
            self._stderr_chunks.append(chunk)

    async def chunks(self):
        if self.process.stdout is None:
            raise RuntimeError("yt-dlp stdout is not available")
        while True:
            loop = asyncio.get_running_loop()
            chunk = await loop.run_in_executor(None, self.process.stdout.read, self.chunk_size)
            if not chunk:
                break
            yield chunk
        loop = asyncio.get_running_loop()
        return_code = await loop.run_in_executor(None, self.process.wait)
        if self._stderr_thread:
            self._stderr_thread.join(timeout=5)
        # Log any stderr output
        if self._stderr_chunks:
            text = b"".join(self._stderr_chunks).decode("utf-8", errors="replace").strip()
            if text:
                for line in text.splitlines():
                    if line.strip():
                        logger.warning("yt-dlp: %s", line)
        if return_code:
            raise subprocess.CalledProcessError(return_code, self.process.args)

    async def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                loop = asyncio.get_running_loop()
                await asyncio.wait_for(loop.run_in_executor(None, self.process.wait), timeout=10)
            except asyncio.TimeoutError:
                self.process.kill()
                await loop.run_in_executor(None, self.process.wait)
        if self.process.stdout:
            self.process.stdout.close()


def _yt_dlp_path(config: Dict[str, Any]) -> str:
    """Return the yt-dlp executable path, preferring the virtual environment."""
    venv_path = os.path.join(sys.prefix, "bin", "yt-dlp")
    if os.path.exists(venv_path):
        return venv_path
    return "yt-dlp"


def _max_height(config: Dict[str, Any]) -> int:
    return int(config.get("quality", {}).get("max_height", 1080))


def _temp_path_from_config(config: Dict[str, Any]) -> str:
    archive = config.get("archive", {})
    root = os.path.abspath(os.path.expanduser(archive.get("download_path", "VODs")))
    temp_rel = archive.get("temp_path", os.path.join(root, ".tmp"))
    return os.path.abspath(os.path.expanduser(temp_rel))


def build_download_command(url: str, output_template: str, config: Dict[str, Any], height: Optional[int] = None) -> List[str]:
    max_height = height if height is not None else _max_height(config)
    yt_dlp = _yt_dlp_path(config)
    temp_path = _temp_path_from_config(config)
    return [
        yt_dlp, url,
        "-o", output_template,
        "-f", "bestvideo[height<=%s]+bestaudio/best[height<=%s]/best" % (max_height, max_height),
        "--hls-use-mpegts",
        "--hls-use-mpegts",
        "--no-part",
        "--no-warnings",
        "--no-progress",
        "--no-simulate",
        "--print", "after_move:filepath",
        "--paths", "temp:" + temp_path,
    ]


def build_stream_command(url: str, config: Dict[str, Any], height: Optional[int] = None) -> List[str]:
    """Use a single muxed format so yt-dlp can emit a sequential media stream.

    ``height`` caps the selected resolution (e.g. 160, 720, 1080). When omitted,
    the configured ``quality.max_height`` is used.
    """
    max_height = height if height is not None else _max_height(config)
    yt_dlp = _yt_dlp_path(config)
    temp_path = _temp_path_from_config(config)
    concurrent_fragments = str(
        config.get("archive", {}).get("concurrent_fragments", 4)
    )
    return [
        yt_dlp, url,
        "-o", "-",
        "-f", "best[height<=%s][acodec!=none]/best[acodec!=none]" % max_height,
        "--hls-use-mpegts",
        "--no-part",
        "--no-warnings",
        "--quiet",
        "--concurrent-fragments", concurrent_fragments,
        "--retries", "10",
        "--fragment-retries", "10",
        "--paths", "temp:" + temp_path,
    ]


def _temp_path() -> str:
    # Deprecated: use _temp_path_from_config(config) instead.
    # Kept for backward compatibility with any callers that don't pass config.
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "VODs",
        ".tmp",
    )


def start_stream(url: str, config: Dict[str, Any], filename: str, height: Optional[int] = None) -> YtDlpStream:
    command = build_stream_command(url, config, height=height)
    temp_path = _temp_path_from_config(config)
    os.makedirs(temp_path, exist_ok=True)
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        cwd=temp_path,
    )
    return YtDlpStream(
        process,
        filename,
        chunk_size=int(config.get("telegram", {}).get(
            "stream_read_bytes",
            config.get("telegram", {}).get("upload_chunk_bytes", 1024 * 1024),
        )),
    )


class _BytesStream:
    """In-memory byte stream compatible with YtDlpStream's interface."""

    def __init__(self, data: bytes, filename: str):
        self.data = data
        self.filename = filename
        self._offset = 0

    async def chunks(self):
        while self._offset < len(self.data):
            chunk = self.data[self._offset:self._offset + 1024 * 1024]
            self._offset += len(chunk)
            yield chunk

    async def close(self) -> None:
        return None


class _TeeStream:
    """Tee one async byte source to two independent chunk streams with backpressure.

    Each chunk from the source is delivered to both ``video_chunks()`` and
    ``audio_chunks()``. Bounded queues prevent unbounded memory growth when one
    consumer is slower than the other.
    """

    def __init__(self, source: Any, max_queue_size: int = 8):
        self.source = source
        self._video_queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue_size)
        self._audio_queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue_size)
        self._tee_task: Optional[asyncio.Task] = None
        self._started = False

    async def _tee(self) -> None:
        try:
            async for chunk in self.source.chunks():
                await self._video_queue.put(chunk)
                await self._audio_queue.put(chunk)
        except BaseException as exc:
            await self._video_queue.put(exc)
            await self._audio_queue.put(exc)
            return
        await self._video_queue.put(None)
        await self._audio_queue.put(None)

    def _ensure_started(self) -> None:
        if not self._started:
            self._tee_task = asyncio.create_task(self._tee())
            self._started = True

    async def video_chunks(self):
        self._ensure_started()
        while True:
            chunk = await self._video_queue.get()
            if chunk is None:
                break
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def audio_chunks(self):
        self._ensure_started()
        while True:
            chunk = await self._audio_queue.get()
            if chunk is None:
                break
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def close(self) -> None:
        if self._tee_task and not self._tee_task.done():
            await self._tee_task
        await self.source.close()


class _SubprocessPipeStream:
    """Wrap a subprocess stdout pipe as an async chunk source."""

    def __init__(self, process: subprocess.Popen, filename: str, chunk_size: int = 1024 * 1024):
        self.process = process
        self.filename = filename
        self.chunk_size = chunk_size

    async def chunks(self):
        if self.process.stdout is None:
            raise RuntimeError("subprocess stdout is not available")
        loop = asyncio.get_running_loop()
        while True:
            chunk = await loop.run_in_executor(None, self.process.stdout.read, self.chunk_size)
            if not chunk:
                break
            yield chunk
        await loop.run_in_executor(None, self.process.stdout.close)
        return_code = await loop.run_in_executor(None, self.process.wait)
        if return_code:
            raise subprocess.CalledProcessError(return_code, self.process.args)

    async def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                loop = asyncio.get_running_loop()
                await asyncio.wait_for(
                    loop.run_in_executor(None, self.process.wait), timeout=10
                )
            except asyncio.TimeoutError:
                self.process.kill()
                await loop.run_in_executor(None, self.process.wait)
