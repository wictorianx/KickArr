#!/bin/bash
# Benchmark: concurrent_fragments vs RAM + throughput
# Streams VOD 144107623 at 160p for each fragment count.
set -u

cd /home/pi/repos/kickarr
CONFIG="config/config.yaml"
cp "$CONFIG" "$CONFIG.bak"

VOD="144107623"
RES="160p"

reset_archive() {
  .venv/bin/python - <<'PY'
import sqlite3
con = sqlite3.connect('data/kickarr.db')
con.execute("DELETE FROM vod_archive_segments WHERE vod_id=? AND kind=?", ('144107623','160p'))
con.execute("DELETE FROM vod_archives WHERE vod_id=? AND kind=?", ('144107623','160p'))
con.execute("UPDATE vods SET status='pending', attempts=0, last_error=NULL WHERE id=?", ('144107623',))
con.commit()
con.close()
PY
}

set_frags() {
  sed -i "s/concurrent_fragments: [0-9]*/concurrent_fragments: $1/" "$CONFIG"
}

run_one() {
  local frags=$1
  echo "=== Testing concurrent_fragments=$frags ==="
  set_frags "$frags"
  reset_archive
  sudo systemctl restart kickarr.service
  sleep 3

  local start=$(date +%s)
  local peak_rss=0
  local last_mi=0
  local status="unknown"
  local duration=0

  # Monitor for up to 15 minutes
  for i in $(seq 1 180); do
    # Sample yt-dlp RSS
    local rss
    rss=$(ps aux | grep "[y]t-dlp" | awk '{print $6}' | head -1)
    if [ -n "$rss" ] && [ "$rss" -gt "$peak_rss" ]; then
      peak_rss=$rss
    fi

    # Check completion
    if journalctl -u kickarr -n 8 --no-pager 2>/dev/null | grep -q "Archived VOD 144107623 as 160p"; then
      status="completed"
      break
    fi
    # Check failure
    if journalctl -u kickarr -n 8 --no-pager 2>/dev/null | grep -qE "All resolution uploads failed|PermanentArchiveError"; then
      status="failed"
      break
    fi

    # Check if yt-dlp died without completion (stream ended)
    if ! ps aux | grep -q "[y]t-dlp"; then
      # Give it a moment to see if ffmpeg/yt-dlp restarts
      sleep 3
      if ! ps aux | grep -q "[y]t-dlp"; then
        status="stopped"
        break
      fi
    fi

    sleep 5
  done

  local end=$(date +%s)
  duration=$((end - start))

  # Last Streamed MiB from logs
  local mi
  mi=$(journalctl -u kickarr --no-pager 2>/dev/null | grep "Streamed [0-9]* MiB of VOD 144107623" | tail -1 | grep -oP 'Streamed \K[0-9]+')
  [ -z "$mi" ] && mi=0

  # Final DB check for segment size
  local seg_size
  seg_size=$(.venv/bin/python -c "
import sqlite3,json
con=sqlite3.connect('data/kickarr.db')
r=con.execute(\"SELECT metadata FROM vod_archive_segments WHERE vod_id='144107623' AND kind='160p'\").fetchone()
con.close()
if r:
  m=json.loads(r[0] or '{}')
  print(int(m.get('size_bytes',0))//(1024*1024))
else:
  print(0)
" 2>/dev/null)
  [ -z "$seg_size" ] && seg_size=0

  # Use DB size if available (more accurate), else log MiB
  local final_mi=$seg_size
  [ "$final_mi" -eq 0 ] && final_mi=$mi

  local mbs="0.00"
  if [ "$duration" -gt 0 ]; then
    mbs=$(echo "scale=2; $final_mi / $duration" | bc 2>/dev/null || echo "0.00")
  fi

  echo "frags=$frags status=$status duration=${duration}s peak_rss=${peak_rss}KB final=${final_mi}MiB speed=${mbs}MiB/s"
  echo "$frags|$status|$duration|$peak_rss|$final_mi|$mbs" >> /tmp/bench_results.txt

  sudo systemctl stop kickarr.service
  sleep 2
}

: > /tmp/bench_results.txt

for f in 1 2 4 8; do
  run_one "$f"
done

# Restore
cp "$CONFIG.bak" "$CONFIG"
rm -f "$CONFIG.bak"
sudo systemctl start kickarr.service

echo ""
echo "=== BENCHMARK RESULTS ==="
echo "Fragments | Status | Duration(s) | Peak RSS(KB) | Final(MiB) | Speed(MiB/s)"
echo "--------- | ------ | ----------- | ------------ | ---------- | -----------"
while IFS='|' read -r f st dur rss mi mbs; do
  printf "%-9s | %-6s | %-11s | %-12s | %-10s | %s\n" "$f" "$st" "$dur" "$rss" "$mi" "$mbs"
done < /tmp/bench_results.txt
