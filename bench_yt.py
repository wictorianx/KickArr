#!/usr/bin/env python3
"""Benchmark yt-dlp concurrent_fragments vs RAM/speed for kickarr streaming."""
import subprocess, time, os, signal, json, resource, sys

URL = "https://kick.com/jahrein/videos/01a27f8b-7298-7261-9849-3b92aad61e72"
TMP = "/mnt/ssd/kickarr/.tmp"
RESULTS = "/home/pi/repos/kickarr/bench_results.jsonl"

os.makedirs(TMP, exist_ok=True)

def run_fragment_test(frags, duration=60):
    """Run yt-dlp for `duration` seconds, measure peak RSS and throughput."""
    cmd = [
        "/home/pi/repos/kickarr/.venv/bin/python3",
        "/home/pi/repos/kickarr/.venv/bin/yt-dlp",
        URL,
        "-o", "-",
        "-f", "best[height<=1080][acodec!=none]/best[acodec!=none]",
        "--hls-use-mpegts", "--no-part", "--no-warnings", "--quiet",
        "--concurrent-fragments", str(frags),
        "--retries", "5", "--fragment-retries", "5",
        "--paths", f"temp:{TMP}",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    start = time.time()
    peak_rss = 0
    try:
        while time.time() - start < duration:
            try:
                with open(f"/proc/{proc.pid}/status") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            rss_kb = int(line.split()[1])
                            peak_rss = max(peak_rss, rss_kb)
                            break
            except (FileNotFoundError, ProcessLookupError, ValueError):
                break
            time.sleep(1)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    elapsed = time.time() - start
    # Count bytes written to temp dir during the run
    total_bytes = 0
    for root, _, files in os.walk(TMP):
        for fn in files:
            try:
                total_bytes += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    # Clean temp dir for next run
    for root, _, files in os.walk(TMP, topdown=False):
        for fn in files:
            try:
                os.remove(os.path.join(root, fn))
            except OSError:
                pass

    mib_s = (total_bytes / (1024 * 1024)) / elapsed if elapsed > 0 else 0
    return {
        "concurrent_fragments": frags,
        "elapsed_s": round(elapsed, 1),
        "peak_rss_mib": round(peak_rss / 1024, 1),
        "total_mib": round(total_bytes / (1024 * 1024), 1),
        "mib_per_s": round(mib_s, 2),
    }

if __name__ == "__main__":
    frags_list = [int(x) for x in sys.argv[1:]] or [1, 2, 4, 8]
    results = []
    for frags in frags_list:
        print(f"=== Testing concurrent_fragments={frags} ({60}s) ===", flush=True)
        r = run_fragment_test(frags)
        results.append(r)
        print(json.dumps(r), flush=True)
        with open(RESULTS, "a") as f:
            f.write(json.dumps(r) + "\n")
        time.sleep(3)
    print("\n=== SUMMARY ===")
    for r in results:
        print(r)
