"""Reproduce the yt-dlp crash with stderr captured to a file."""
import subprocess
import time
import sys
import os

cmd = [
    os.path.join(sys.prefix, "bin", "yt-dlp"),
    "https://kick.com/jahrein/videos/01a7f8b-7298-7261-9849-3b92aad61e72",
    "-o", "-",
    "-f", "best[height<=1080][acodec!=none]/best[acodec!=none]",
    "--hls-use-mpegts", "--no-part", "--no-warnings", "--quiet", "--concurrent-fragments", "8",
]

# Fix the URL - it was truncated above
cmd[1] = "https://kick.com/jahrein/videos/01a27f8b-7298-7261-9849-3b92aad61e72"

stderr_file = open("/tmp/ytdlp_stderr.log", "wb")
proc = subprocess.Popen(
    cmd,
    stdout=subprocess.PIPE,
    stderr=stderr_file,
    bufsize=0,
)

start = time.time()
data = b''
chunks = 0
while time.time() - start < 60:
    chunk = proc.stdout.read(65536)
    if chunk:
        data += chunk
        chunks += 1
        print(f"Chunk {chunks}: {len(chunk)} bytes, total {len(data)}", flush=True)
    else:
        if proc.poll() is not None:
            break
    time.sleep(0.05)

rc = proc.wait()
stderr_file.close()

print(f"\nReturn code: {rc}")
print(f"Total data: {len(data)} bytes in {chunks} chunks")
print(f"Elapsed: {time.time() - start:.1f}s")

with open("/tmp/ytdlp_stderr.log", "rb") as f:
    stderr = f.read()
print(f"Stderr ({len(stderr)} bytes):")
print(stderr.decode("utf-8", errors="replace")[:3000])
