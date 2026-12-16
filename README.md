# KickArr

KickArr monitors Kick streamers and archives completed VODs. The Kick/yt-dlp discovery and download flow remains separate from the archive destinations, so uploads and custom post-processing can be changed independently.

## Features

- Scheduled Kick VOD discovery and a persistent SQLite queue.
- Configurable local download, temporary, and database paths.
- Telegram MTProto archive adapter with bounded-memory, no-local-file streaming; optional Bot API adapter remains available.
- Configurable local retention, retries, transfer mode, and multiple required/optional destinations.
- Telegram message references recorded in SQLite and shown in the dashboard.
- Optional trusted Python extension hooks and pluggable archive adapter classes.
- Startup recovery requeues tasks interrupted by a service crash.
- Kick discovery falls back to a VOD page URL when KickAPI omits its direct media source.

## Install

Install Python, `yt-dlp`, and `ffmpeg` (ffmpeg is used by yt-dlp for some formats), then install Python dependencies:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp config/config.example.yaml config/config.yaml
```

The default MTProto transport is included in `requirements.txt`. Only install the larger optional aiogram dependency set if you choose the legacy HTTP Bot API backend: `pip install -r requirements-botapi.txt`.

Set `streamers` and review `config/config.yaml`. Keep credentials out of YAML and source control. The default MTProto backend needs the bot token from BotFather plus an API ID and API hash from Telegram's API development tools. Set the environment variables named in the config (defaults shown):

```bash
export TELEGRAM_BOT_TOKEN='your-bot-token'
export TELEGRAM_API_ID='your-api-id'
export TELEGRAM_API_HASH='your-api-hash'
```

Create a private Telegram channel for the archive, add the bot as an administrator with permission to post messages, then list the chats the bot can see:

```bash
python -m app.archive.list_chats
```

Copy that channel's numeric ID into `telegram.chat_id`. The first run creates a private Telethon session file under `data/`; treat it like a credential and never publish it. Run `python -m app.archive.check` to verify MTProto authorization, membership, and channel post rights. Then test one short VOD without invoking the scanner or writing to the archive DB:

```bash
python test.py --url 'https://kick.com/channel/videos/...' --title 'short test'
```

This sends real Telegram message(s) but does not record them as normal VOD history; remove the test messages manually when done.

The project does not currently implement a YouTube upload destination. `yt-dlp` remains the Kick VOD downloader; archive destinations are separate and can be extended with plugins. Only the configured Telegram destination is enabled in the example.

## Transfer behavior and storage

The example uses:

```yaml
archive:
  transfer_mode: stream
  fallback_to_disk: true
  download_path: "VODs"
  temp_path: "VODs/.tmp"
  keep_local: false
```

`stream` asks yt-dlp for a single muxed format and pipes its output to the MTProto uploader. The uploader sends streamed `upload.saveBigFilePart` requests in bounded parts; `telegram.upload_part_bytes` is configurable from 1 KiB through Telegram's 512 KiB maximum and must divide 512 KiB evenly. `telegram.in_flight_parts` controls parallel requests (and memory use), while `telegram.stream_read_bytes` controls yt-dlp's read buffer. Defaults are 512 KiB parts, two in flight, and 1 MiB source reads. It does not stage a complete VOD on the Pi or a Bot API server. Telegram supports uploads where the final size is not known in advance. This keeps application memory bounded to a few parts, though it still uses network bandwidth and Telegram may impose account/file-part limits. A Telegram send accepted by the server whose reply is lost can still produce a duplicate on retry.

The checked-in example enables `fallback_to_disk` for hosts with scratch storage. The private runtime config currently disables it until storage is available; stream failures are retried without making a full local VOD. Once storage is ready, enable fallback to improve recovery. With fallback on, KickArr downloads to `temp_path`, uploads that file in MTProto parts, and removes it after required delivery succeeds when `keep_local` is false. Failed staged files are retained and reused on retry. `max_file_parts: 4000` at 512 KiB per part is about a 2 GiB ceiling **per Telegram document**; longer VODs are automatically split into numbered Telegram documents. The saved manifest lets restore concatenate those documents back into the original stream. Telegram's effective part limits can vary; if Telegram rejects a segment limit, the task is marked failed rather than repeatedly retransmitted.

Set `transfer_mode: download_then_upload` for the more retryable disk-first path. In this mode, `temp_path` needs room for at least one full VOD. Successful downloads are moved to `download_path` before upload; set `keep_local: true` to retain that copy. Put both paths on storage sized for your VODs and monitor free space on the Pi.

`database.path` can also be moved to persistent storage. Back up this SQLite file and `data/telegram_mtproto.session`: the database has the queue/message references, while the session authenticates the bot. Restore a VOD by its KickArr ID with `python -m app.archive.restore VOD_ID /path/to/output`. A restore writes the requested output file to local storage, so attach adequate storage before restoring large VODs.

## Telegram transports

The default `telegram_mtproto` backend uses Telethon with bot authorization. It needs `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and the BotFather token, but does not need a self-hosted Bot API server. Telegram's MTProto file API supports streamed uploads of unknown final size; this project uses the low-level part API rather than Telethon's convenience upload for unknown-size streams (which can buffer data). Telegram still applies account/file-part limits and rate limits.

The older `telegram_bot_api` adapter remains available as an optional destination. Telegram's hosted Bot API has tighter upload/download limits. Its official local Bot API server supports larger uploads, but stages multipart uploads in temporary storage on the server host; use that adapter only if that temporary disk use is acceptable. Configure `telegram_bot_api.api_base_url` and `local_bot_api_server` for it, secure remote access with HTTPS or a private network, and verify limits for the server version you run.

## Multiple destinations and extensions

Destinations are listed under `archive.backends`. Telegram is the built-in adapter. Add a custom adapter by providing an importable class path:

```yaml
archive:
  backends:
    - type: telegram_mtproto
      enabled: true
      required: true
    - type: plugin
      class: "my_archive.s3:S3Archive"
      enabled: false
      required: false
```

A destination class receives `(config, entry)` and implements `upload(file_path, vod)`, returning an `ArchiveResult`. It may also implement `download(remote_id, destination)`; a backend may offer `upload_stream(source, vod)` to support pipe mode. Backend failures marked `required: true` fail the VOD; optional destinations are logged and do not block completion.

Trusted extensions can be configured under `extensions.plugins` as `python.module:ClassName`. Optional hooks are `before_download(vod, **context)`, `after_download(vod, file_path=...)`, `after_upload(vod, archives=...)`, and `on_error(vod, error=...)`. Keep extensions local and trusted: they execute Python code in the service process.

## Run and monitor

From the project directory, make the launcher executable and start it:

```bash
chmod +x run.sh
./run.sh
```

The launcher uses `.venv/bin/python` when the virtual environment from the install steps exists; otherwise it uses `python3`.

The web dashboard is at `http://localhost:5000` and binds to loopback by default. It shows task status and links to Telegram messages when a public/channel message URL is available. The SQLite `vod_archives` table stores backend-specific remote references, chat/message IDs, and message URL for monitoring and restore workflows. The dashboard has no authentication; if you change `web.host` to expose it, put it behind a trusted reverse proxy/authentication layer. A task that exhausts `archive.max_task_attempts` is marked failed; requeue it with `python -m app.archive.retry VOD_ID` after fixing the cause. Discovery and queue processing start immediately at service launch; then they run at their configured intervals. The initial scan may enqueue every VOD returned for a streamer, so keep `streamers` empty until you choose whether to backfill history.

For a headless systemd deployment, edit `kickarr.service` for your user/project path, create `/etc/kickarr/kickarr.env` containing `TELEGRAM_BOT_TOKEN=...`, `TELEGRAM_API_ID=...`, and `TELEGRAM_API_HASH=...` (keep it root-owned with mode `600`), then install and enable the unit. It uses `run.sh` to launch the scheduler and dashboard. Keep the service in a single instance: the scheduler is configured for one active download task at a time.

## License and publishing

This project includes a GNU GPL version 3 license; see `LICENSE` and preserve its notices when redistributing modified versions. Runtime secrets/configuration, SQLite state, and downloaded VODs should not be published. `.gitignore` excludes the local config, database, and default VOD directory; it cannot untrack files already committed, and any custom archive paths should also be excluded before publishing. Archive only content you have permission to retain and share.

## Tests

Run the test suite from the project directory:

```bash
python -m unittest app.test
```
