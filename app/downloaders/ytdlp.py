"""yt-dlp commands and bounded-memory stdout streaming."""
import asyncio
import subprocess
from typing import Any, Dict, List


class YtDlpStream:
    """A one-shot, bounded-memory stream backed by a yt-dlp subprocess."""

    def __init__(self, process: subprocess.Popen, filename: str, chunk_size: int = 1024 * 1024):
        self.process = process
        self.filename = filename
        self.chunk_size = chunk_size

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


def _max_height(config: Dict[str, Any]) -> int:
    return int(config.get("quality", {}).get("max_height", 1080))


def build_download_command(url: str, output_template: str, config: Dict[str, Any]) -> List[str]:
    max_height = _max_height(config)
    return [
        "yt-dlp", url,
        "-o", output_template,
        "-f", "bestvideo[height<=%s]+bestaudio/best[height<=%s]/best" % (max_height, max_height),
        "--hls-use-mpegts",
        "--no-part",
        "--no-warnings",
        "--no-progress",
        "--no-simulate",
        "--print", "after_move:filepath",
    ]


def build_stream_command(url: str, config: Dict[str, Any]) -> List[str]:
    """Use a single muxed format so yt-dlp can emit a sequential media stream."""
    max_height = _max_height(config)
    return [
        "yt-dlp", url,
        "-o", "-",
        "-f", "best[height<=%s][acodec!=none]/best[acodec!=none]" % max_height,
        "--hls-use-mpegts",
        "--no-part",
        "--no-warnings",
        "--quiet",
    ]


def start_stream(url: str, config: Dict[str, Any], filename: str) -> YtDlpStream:
    command = build_stream_command(url, config)
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    return YtDlpStream(
        process,
        filename,
        chunk_size=int(config.get("telegram", {}).get(
            "stream_read_bytes",
            config.get("telegram", {}).get("upload_chunk_bytes", 1024 * 1024),
        )),
    )
