import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from app.archive.base import PermanentArchiveError
from app.archive.extensions import ExtensionManager
from app.archive.factory import create_backends
from app.core.active_hours import within_active_hours
from app.downloaders.ytdlp import (
    build_download_command,
    start_stream,
    _BytesStream,
    _temp_path_from_config,
    _TeeStream,
    _SubprocessPipeStream,
)
from app.models.database import KickDB


class _PermanentStreamError(Exception):
    """Wrapper to re-raise PermanentArchiveError from _upload_stream's resolution loop."""
    def __init__(self, exc: PermanentArchiveError):
        self.exc = exc
        super().__init__(str(exc))


logger = logging.getLogger(__name__)


def _database_path(config: Dict[str, Any]) -> str:
    return config.get("database", {}).get("path", "data/kickarr.db")


def _safe_name(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return value[:180] or "vod"


def _vod_dict(task: Any) -> Dict[str, Any]:
    return {key: task[key] for key in task.keys()}


def _extract_audio(video_path: str, config: Dict[str, Any]) -> Optional[str]:
    """Extract an audio-only m4a file from a downloaded video using ffmpeg."""
    if not config.get("archive", {}).get("extract_audio", False):
        return None
    audio_path = os.path.splitext(video_path)[0] + ".m4a"
    if os.path.exists(audio_path):
        return os.path.abspath(audio_path)
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", video_path,
                "-vn", "-acodec", "copy", "-map", "0:a:0?",
                audio_path,
            ],
            check=True,
            capture_output=True,
        )
        if os.path.isfile(audio_path) and os.path.getsize(audio_path) > 0:
            logger.info("Extracted audio to %s", audio_path)
            return os.path.abspath(audio_path)
        logger.warning("ffmpeg produced an empty audio file for %s", video_path)
        return None
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        logger.warning("Audio extraction failed for %s: %s", video_path, exc)
        return None


def _download_to_disk(vod: Dict[str, Any], config: Dict[str, Any], height: Optional[int] = None) -> str:
    archive = config.get("archive", {})
    root = os.path.abspath(os.path.expanduser(archive.get("download_path", "VODs")))
    temporary_root = os.path.abspath(os.path.expanduser(archive.get("temp_path", os.path.join(root, ".tmp"))))
    output_dir = os.path.join(root, _safe_name(vod.get("streamer", "unknown")))
    # Isolate scratch data by VOD so crashes/retries cannot collide with another task.
    temporary_dir = os.path.join(
        temporary_root,
        _safe_name(vod.get("streamer", "unknown")),
        _safe_name(str(vod["id"])),
    )
    os.makedirs(output_dir, exist_ok=True)
    if os.path.isdir(temporary_dir):
        shutil.rmtree(temporary_dir)
    os.makedirs(temporary_dir, exist_ok=True)

    template = archive.get(
        "filename_template",
        "%(upload_date)s - %(title)s [%(id)s].%(ext)s",
    )
    output_template = os.path.join(temporary_dir, template)
    command = build_download_command(vod["url"], output_template, config, height=height)
    logger.info("Downloading VOD %s to temporary storage", vod["id"])
    max_retries = max(1, int(config.get("archive", {}).get("download_retries", 3)))
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            temp_path = _temp_path_from_config(config)
            os.makedirs(temp_path, exist_ok=True)
            completed = subprocess.run(command, check=True, capture_output=True, text=True, timeout=300, cwd=temp_path)
            break
        except Exception as exc:
            last_error = exc
            if attempt < max_retries:
                logger.warning("Download attempt %s/%s failed for VOD %s; retrying", attempt, max_retries, vod["id"])
                continue
            raise
        printed_paths = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        if not printed_paths:
            raise RuntimeError("yt-dlp completed without reporting the downloaded file path")
        downloaded_path = printed_paths[-1]
        if not os.path.isabs(downloaded_path):
            downloaded_path = os.path.abspath(downloaded_path)
        if not os.path.isfile(downloaded_path):
            raise FileNotFoundError("yt-dlp reported a missing output file: %s" % downloaded_path)
        if os.path.getsize(downloaded_path) <= 0:
            raise RuntimeError("yt-dlp produced an empty VOD file")

        final_path = os.path.join(output_dir, os.path.basename(downloaded_path))
        if os.path.abspath(downloaded_path) != os.path.abspath(final_path):
            final_path = shutil.move(downloaded_path, final_path)
        try:
            os.rmdir(temporary_dir)
        except OSError:
            pass

        # Extract audio if enabled
        audio_path = _extract_audio(final_path, config)
        if audio_path:
            try:
                from app.models.database import KickDB
                db_path = config.get("database", {}).get("path", "data/kickarr.db")
                with KickDB(db_path) as db:
                    db.update_audio_path(vod["id"], audio_path)
            except Exception:
                logger.exception("Failed to persist audio path for %s", vod["id"])

        return os.path.abspath(final_path)


def _get_or_download(vod: Dict[str, Any], config: Dict[str, Any], db: KickDB, height: Optional[int] = None) -> str:
    existing = vod.get("local_path")
    if existing and os.path.isfile(existing):
        logger.info("Reusing staged VOD %s at %s", vod["id"], existing)
        return existing
    file_path = _download_to_disk(vod, config, height=height)
    db.update_local_path(vod["id"], file_path)
    vod["local_path"] = file_path
    return file_path


def _resolutions(config: Dict[str, Any]) -> List[int]:
    raw = config.get("archive", {}).get("resolutions")
    if raw:
        return [int(r) for r in raw]
    return [int(config.get("quality", {}).get("max_height", 1080))]


def _kind_for_height(height: int) -> str:
    return "%dp" % height


def _upload_file(vod: Dict[str, Any], file_path: str, backends: List[Any], db: KickDB, kind: str = "main") -> None:
    required_failures = []
    existing = {(row["backend"], row["kind"]) for row in db.get_archives(vod["id"])}
    for backend, required in backends:
        if (backend.name, kind) in existing:
            logger.info("VOD %s already has an archive reference for %s/%s; skipping duplicate upload", vod["id"], backend.name, kind)
            continue
        try:
            if getattr(backend, "supports_segment_resume", False):
                segments = db.get_archive_segments(vod["id"], backend.name, kind=kind)
                result = backend.upload(
                    file_path,
                    vod,
                    completed_segments=segments,
                    on_segment=lambda index, part: db.save_archive_segment(vod["id"], backend.name, index, part, kind=kind),
                )
            else:
                result = backend.upload(file_path, vod)
            db.save_archive_result(vod["id"], result, kind=kind)
            logger.info("Archived VOD %s with %s/%s", vod["id"], result.backend, kind)
        except Exception as exc:
            logger.exception("Archive backend %s failed for VOD %s", getattr(backend, "name", "unknown"), vod["id"])
            if required:
                required_failures.append(exc)
    if required_failures:
        raise RuntimeError("One or more required archive backends failed") from required_failures[0]


class _ChunkIteratorSource:
    """Wrap an async chunk iterator as a stream source with filename and close."""

    def __init__(self, chunk_iterator, filename: str):
        self._iterator = chunk_iterator
        self.filename = filename

    async def chunks(self):
        async for chunk in self._iterator:
            yield chunk

    async def close(self) -> None:
        return None


async def _feed_ffmpeg_stdin(tee: _TeeStream, ffmpeg_proc: subprocess.Popen) -> None:
    """Feed audio chunks from the tee into ffmpeg's stdin."""
    loop = asyncio.get_running_loop()
    try:
        async for chunk in tee.audio_chunks():
            await loop.run_in_executor(None, ffmpeg_proc.stdin.write, chunk)
            await loop.run_in_executor(None, ffmpeg_proc.stdin.flush)
    finally:
        await loop.run_in_executor(None, ffmpeg_proc.stdin.close)


async def _upload_stream_with_audio(
    source: Any,
    vod: Dict[str, Any],
    config: Dict[str, Any],
    backend: Any,
    db: KickDB,
    height: int,
    kind: str,
) -> tuple:
    """Upload video and extract/upload audio in parallel from one yt-dlp stream.

    No complete VOD is written to disk. The stream is teed: video goes straight
    to Telegram, audio is piped through ffmpeg (copy codec) and uploaded as a
    separate archive kind.
    """
    tee = _TeeStream(source)

    ffmpeg_proc = subprocess.Popen(
        [
            "ffmpeg", "-y",
            "-i", "pipe:0",
            "-vn", "-acodec", "copy",
            "-f", "matroska",
            "pipe:1",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    feed_task = asyncio.create_task(_feed_ffmpeg_stdin(tee, ffmpeg_proc))

    try:
        # Upload video while ffmpeg consumes audio chunks in the background.
        video_name = "%s - %sp - %s.ts" % (
            _safe_name(vod.get("streamer", "Kick"))[:80],
            height,
            _safe_name(vod.get("title", vod["id"]))[:120],
        )
        video_source = _ChunkIteratorSource(tee.video_chunks(), video_name)
        segments = db.get_archive_segments(vod["id"], backend.name, kind=kind)
        video_result = await backend._upload_source(
            video_source,
            vod,
            completed_segments=segments,
            on_segment=lambda index, part, k=kind: db.save_archive_segment(vod["id"], backend.name, index, part, kind=k),
        )

        # Video upload done; ffmpeg has all audio input. Close stdin and upload audio.
        await feed_task

        audio_kind = "%s-audio" % kind
        audio_name = "%s - %sp - audio.mka" % (
            _safe_name(vod.get("streamer", "Kick"))[:80],
            height,
            _safe_name(vod.get("title", vod["id"]))[:120],
        )
        audio_segments = db.get_archive_segments(vod["id"], backend.name, kind=audio_kind)
        audio_source = _SubprocessPipeStream(ffmpeg_proc, audio_name)
        audio_result = await backend._upload_source(
            audio_source,
            vod,
            completed_segments=audio_segments,
            on_segment=lambda index, part, k=audio_kind: db.save_archive_segment(vod["id"], backend.name, index, part, kind=k),
        )

        return video_result, audio_result
    finally:
        await tee.close()
        if ffmpeg_proc.poll() is None:
            ffmpeg_proc.terminate()


def _upload_stream(vod: Dict[str, Any], config: Dict[str, Any], backends: List[Any], db: KickDB) -> None:
    if len(backends) != 1 or not callable(getattr(backends[0][0], "upload_stream", None)):
        raise RuntimeError("Streaming requires exactly one backend with upload_stream support")
    backend = backends[0][0]
    resolutions = _resolutions(config)
    save_metadata = bool(config.get("archive", {}).get("save_metadata", True))
    extract_audio = bool(config.get("archive", {}).get("extract_audio", False))
    failures = []
    successes = 0
    for height in resolutions:
        kind = _kind_for_height(height)
        audio_kind = "%s-audio" % kind
        existing = {(row["backend"], row["kind"]) for row in db.get_archives(vod["id"])}
        if (backend.name, kind) in existing and (not extract_audio or (backend.name, audio_kind) in existing):
            logger.info("VOD %s already archived as %s/%s; skipping", vod["id"], backend.name, kind)
            successes += 1
            continue
        name = "%s - %sp - %s.ts" % (
            _safe_name(vod.get("streamer", "Kick"))[:80],
            height,
            _safe_name(vod.get("title", vod["id"]))[:120],
        )
        max_stream_retries = max(1, int(config.get("archive", {}).get("stream_retries", 2)))
        stream_ok = False
        last_stream_error = None
        for attempt in range(1, max_stream_retries + 1):
            source = start_stream(vod["url"], config, name, height=height)
            try:
                if extract_audio:
                    video_result, audio_result = asyncio.run(
                        _upload_stream_with_audio(source, vod, config, backend, db, height, kind)
                    )
                    db.save_archive_result(vod["id"], video_result, kind=kind)
                    db.save_archive_result(vod["id"], audio_result, kind=audio_kind)
                    logger.info("Archived VOD %s as %s/%s and %s/%s", vod["id"], video_result.backend, kind, audio_result.backend, audio_kind)
                    successes += 1
                    stream_ok = True
                    if save_metadata:
                        _upload_metadata(vod, config, backend, db, kind)
                        _upload_metadata(vod, config, backend, db, audio_kind)
                    break
                else:
                    if getattr(backend, "supports_segment_resume", False):
                        segments = db.get_archive_segments(vod["id"], backend.name, kind=kind)
                        result = backend.upload_stream(
                            source,
                            vod,
                            completed_segments=segments,
                            on_segment=lambda index, part, k=kind: db.save_archive_segment(vod["id"], backend.name, index, part, kind=k),
                        )
                    else:
                        result = backend.upload_stream(source, vod)
                    db.save_archive_result(vod["id"], result, kind=kind)
                    logger.info("Archived VOD %s as %s/%s", vod["id"], result.backend, kind)
                    successes += 1
                    stream_ok = True
                    if save_metadata:
                        _upload_metadata(vod, config, backend, db, kind)
                    break
            except PermanentArchiveError as exc:
                asyncio.run(source.close())
                raise _PermanentStreamError(exc) from exc
            except Exception as exc:
                last_stream_error = exc
                asyncio.run(source.close())
                if attempt < max_stream_retries:
                    logger.warning("Stream attempt %s/%s failed for VOD %s resolution %sp; retrying", attempt, max_stream_retries, vod["id"], height)
                    continue
                logger.exception("Stream upload failed for VOD %s resolution %sp", vod["id"], height)
                failures.append(last_stream_error)
    if successes == 0 and failures:
        raise RuntimeError("All resolution uploads failed") from failures[0]
    if failures:
        logger.warning("VOD %s archived with %d/%d resolutions; %d failed", vod["id"], successes, len(resolutions), len(failures))


def _upload_metadata(vod: Dict[str, Any], config: Dict[str, Any], backend: Any, db: KickDB, kind: str) -> None:
    """Upload a small JSON sidecar with VOD metadata for the given resolution."""
    metadata = {
        "id": vod.get("id"),
        "streamer": vod.get("streamer"),
        "title": vod.get("title"),
        "url": vod.get("url"),
        "resolution": kind,
        "archived_at": __import__("datetime").datetime.utcnow().isoformat() + "Z",
    }
    payload = json.dumps(metadata, indent=2).encode("utf-8")
    meta_kind = "%s-meta" % kind
    existing = {(row["backend"], row["kind"]) for row in db.get_archives(vod["id"])}
    if (backend.name, meta_kind) in existing:
        return
    source = _BytesStream(payload, "%s.metadata.json" % _safe_name(vod.get("title", vod["id"]))[:120])
    try:
        result = backend.upload_stream(source, vod)
        db.save_archive_result(vod["id"], result, kind=meta_kind)
        logger.info("Uploaded metadata sidecar for VOD %s as %s/%s", vod["id"], backend.name, meta_kind)
    except Exception:
        logger.exception("Metadata upload failed for VOD %s/%s", vod["id"], meta_kind)


def _upload_disk(vod: Dict[str, Any], config: Dict[str, Any], backends: List[Any], db: KickDB, extensions: Any) -> None:
    """Download and upload each configured resolution to disk-based backends."""
    resolutions = _resolutions(config)
    save_metadata = bool(config.get("archive", {}).get("save_metadata", True))
    file_paths = []
    successes = 0
    failures = []
    try:
        for height in resolutions:
            kind = _kind_for_height(height)
            db.update_status(vod["id"], "downloading")
            file_path = _get_or_download(vod, config, db, height=height)
            file_paths.append(file_path)
            extensions.emit("after_download", vod, file_path=file_path)
            db.update_status(vod["id"], "uploading")
            try:
                _upload_file(vod, file_path, backends, db, kind=kind)
                successes += 1
                if save_metadata:
                    for backend, _ in backends:
                        _upload_metadata(vod, config, backend, db, kind)
            except Exception as exc:
                logger.exception("Disk upload failed for VOD %s resolution %sp", vod["id"], height)
                failures.append(exc)
    finally:
        # Clean up local copies unless keep_local is enabled.
        if not config.get("archive", {}).get("keep_local", True):
            for file_path in file_paths:
                try:
                    os.remove(file_path)
                except OSError:
                    logger.exception("Could not remove local VOD after upload: %s", file_path)
            db.update_local_path(vod["id"], None)
    if successes == 0 and failures:
        raise RuntimeError("All resolution uploads failed") from failures[0]
    if failures:
        logger.warning("VOD %s archived with %d/%d resolutions; %d failed", vod["id"], successes, len(resolutions), len(failures))


def process_queue(config: Dict[str, Any]) -> None:
    """Process one VOD, then archive it through configured pluggable destinations."""
    if not within_active_hours(config):
        logger.info("Outside the active archive window; no new VOD will be started")
        return

    streamer_slugs = config.get("streamers", [])
    with KickDB(_database_path(config)) as db:
        task = db.claim_next_task(streamer_slugs=streamer_slugs)
        if not task:
            return

        vod = _vod_dict(task)
        v_id = vod["id"]
        # Do not initialize Telegram or plugins when the queue is empty. If setup
        # is incomplete, leave the pending task untouched for a later queue pass.
        try:
            backends = create_backends(config)
            extensions = ExtensionManager(config)
        except Exception:
            logger.exception("Archive backend setup is incomplete; leaving VOD %s pending", v_id)
            return

        resolutions = _resolutions(config)
        kinds = [_kind_for_height(h) for h in resolutions]
        existing = {(row["backend"], row["kind"]) for row in db.get_archives(v_id)}
        required = {(backend.name, kind) for backend, required in backends if required for kind in kinds}
        if required.issubset(existing):
            db.update_status(v_id, "completed")
            logger.info("VOD %s already has all required archive references", v_id)
            return
        db.increment_attempts(v_id)
        try:
            mode = config.get("archive", {}).get("transfer_mode", "download_then_upload")
            if vod.get("local_path") and os.path.isfile(vod["local_path"]):
                mode = "download_then_upload"
            can_stream = len(backends) == 1 and callable(getattr(backends[0][0], "upload_stream", None))
            if mode == "stream" and not can_stream:
                if config.get("archive", {}).get("fallback_to_disk", True):
                    logger.warning("Configured backend(s) cannot stream; using disk fallback")
                    mode = "download_then_upload"
                else:
                    raise RuntimeError("Streaming is unavailable for the configured backend(s)")

            extensions.emit("before_download", vod, config=config)
            if mode == "stream":
                db.update_status(v_id, "streaming")
                try:
                    _upload_stream(vod, config, backends, db)
                except _PermanentStreamError as exc:
                    raise exc.exc from exc
                except Exception:
                    if not config.get("archive", {}).get("fallback_to_disk", True):
                        raise
                    logger.exception("Direct stream/upload failed for %s; retrying via disk", v_id)
                    _upload_disk(vod, config, backends, db, extensions)
            else:
                _upload_disk(vod, config, backends, db, extensions)

            extensions.emit("after_upload", vod, archives=db.get_archives(v_id))
            db.update_status(v_id, "completed")
            logger.info("VOD %s archived successfully", v_id)
        except Exception as exc:
            logger.exception("Failed to process VOD %s", v_id)
            attempts_limit = 1 if isinstance(exc, PermanentArchiveError) else max(
                1, int(config.get("archive", {}).get("max_task_attempts", 5))
            )
            new_status = db.record_failure(v_id, str(exc), attempts_limit)
            if new_status == "pending":
                logger.warning("VOD %s will be retried on a later queue pass", v_id)
            try:
                extensions.emit("on_error", vod, error=exc)
            except Exception:
                logger.exception("Required error hook failed for VOD %s", v_id)


def _finish_local_file(v_id: str, file_path: str, config: Dict[str, Any], db: KickDB) -> None:
    if config.get("archive", {}).get("keep_local", True):
        return
    try:
        os.remove(file_path)
        db.update_local_path(v_id, None)
    except OSError:
        logger.exception("Could not remove local VOD after successful upload: %s", file_path)
