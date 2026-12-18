import asyncio
import logging
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List

from app.archive.base import PermanentArchiveError
from app.archive.extensions import ExtensionManager
from app.archive.factory import create_backends
from app.core.active_hours import within_active_hours
from app.downloaders.ytdlp import build_download_command, start_stream
from app.models.database import KickDB

logger = logging.getLogger(__name__)


def _database_path(config: Dict[str, Any]) -> str:
    return config.get("database", {}).get("path", "data/kickarr.db")


def _safe_name(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return value[:180] or "vod"


def _vod_dict(task: Any) -> Dict[str, Any]:
    return {key: task[key] for key in task.keys()}


def _download_to_disk(vod: Dict[str, Any], config: Dict[str, Any]) -> str:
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
    command = build_download_command(vod["url"], output_template, config)
    logger.info("Downloading VOD %s to temporary storage", vod["id"])
    try:
        completed = subprocess.run(command, check=True, capture_output=True, text=True)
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
        return os.path.abspath(final_path)
    except Exception:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise


def _get_or_download(vod: Dict[str, Any], config: Dict[str, Any], db: KickDB) -> str:
    existing = vod.get("local_path")
    if existing and os.path.isfile(existing):
        logger.info("Reusing staged VOD %s at %s", vod["id"], existing)
        return existing
    file_path = _download_to_disk(vod, config)
    db.update_local_path(vod["id"], file_path)
    vod["local_path"] = file_path
    return file_path


def _upload_file(vod: Dict[str, Any], file_path: str, backends: List[Any], db: KickDB) -> None:
    required_failures = []
    existing_names = {row["backend"] for row in db.get_archives(vod["id"])}
    for backend, required in backends:
        if backend.name in existing_names:
            logger.info("VOD %s already has an archive reference for %s; skipping duplicate upload", vod["id"], backend.name)
            continue
        try:
            if getattr(backend, "supports_segment_resume", False):
                segments = db.get_archive_segments(vod["id"], backend.name)
                result = backend.upload(
                    file_path,
                    vod,
                    completed_segments=segments,
                    on_segment=lambda index, part: db.save_archive_segment(vod["id"], backend.name, index, part),
                )
            else:
                result = backend.upload(file_path, vod)
            db.save_archive_result(vod["id"], result)
            logger.info("Archived VOD %s with %s", vod["id"], result.backend)
        except Exception as exc:
            logger.exception("Archive backend %s failed for VOD %s", getattr(backend, "name", "unknown"), vod["id"])
            if required:
                required_failures.append(exc)
    if required_failures:
        raise RuntimeError("One or more required archive backends failed") from required_failures[0]


def _upload_stream(vod: Dict[str, Any], config: Dict[str, Any], backends: List[Any], db: KickDB) -> None:
    if len(backends) != 1 or not callable(getattr(backends[0][0], "upload_stream", None)):
        raise RuntimeError("Streaming requires exactly one backend with upload_stream support")
    backend = backends[0][0]
    name = "%s - %s.ts" % (
        _safe_name(vod.get("streamer", "Kick"))[:80],
        _safe_name(vod.get("title", vod["id"]))[:150],
    )
    source = start_stream(vod["url"], config, name)
    try:
        if getattr(backend, "supports_segment_resume", False):
            segments = db.get_archive_segments(vod["id"], backend.name)
            result = backend.upload_stream(
                source,
                vod,
                completed_segments=segments,
                on_segment=lambda index, part: db.save_archive_segment(vod["id"], backend.name, index, part),
            )
        else:
            result = backend.upload_stream(source, vod)
        db.save_archive_result(vod["id"], result)
    finally:
        asyncio.run(source.close())


def process_queue(config: Dict[str, Any]) -> None:
    """Process one VOD, then archive it through configured pluggable destinations."""
    if not within_active_hours(config):
        logger.info("Outside the active archive window; no new VOD will be started")
        return

    with KickDB(_database_path(config)) as db:
        task = db.claim_next_task()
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

        existing_names = {row["backend"] for row in db.get_archives(v_id)}
        required_names = {backend.name for backend, required in backends if required}
        if required_names.issubset(existing_names):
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
                except PermanentArchiveError:
                    raise
                except Exception:
                    if not config.get("archive", {}).get("fallback_to_disk", True):
                        raise
                    logger.exception("Direct stream/upload failed for %s; retrying via disk", v_id)
                    db.update_status(v_id, "downloading")
                    file_path = _get_or_download(vod, config, db)
                    extensions.emit("after_download", vod, file_path=file_path)
                    db.update_status(v_id, "uploading")
                    _upload_file(vod, file_path, backends, db)
                    _finish_local_file(v_id, file_path, config, db)
            else:
                db.update_status(v_id, "downloading")
                file_path = _get_or_download(vod, config, db)
                extensions.emit("after_download", vod, file_path=file_path)
                db.update_status(v_id, "uploading")
                _upload_file(vod, file_path, backends, db)
                _finish_local_file(v_id, file_path, config, db)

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
