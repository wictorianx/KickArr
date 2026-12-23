"""One-shot debug script: process exactly one VOD from the queue, then shut down.

Bypasses the active-hours window so you can test outside 03:00–19:00.
Does not use the scheduler — runs a single process_queue pass and exits.

Usage:
    python debug/test.py [--vod-id <id>] [--config config/config.yaml]

If --vod-id is omitted, the oldest pending task is selected.
"""
import argparse
import logging
import os
import signal
import sys

import yaml

from app.archive.factory import create_backends
from app.archive.extensions import ExtensionManager
from app.core.active_hours import within_active_hours
from app.downloaders.ytdlp import start_stream
from app.models.database import KickDB

logger = logging.getLogger(__name__)

_reload_event = {"flag": False}


def _reload_config(signum, frame, config_path, config, backends):
    """Reload config from disk and update uploader settings in place."""
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            new_config = yaml.safe_load(f)
    except (IOError, yaml.YAMLError) as e:
        logger.error("Failed to reload configuration: %s", e)
        return
    if not new_config:
        logger.error("Reloaded configuration is empty or invalid; keeping old config.")
        return
    config.clear()
    config.update(new_config)
    config.setdefault("archive", {}).setdefault("active_hours", {})["enabled"] = False
    for backend, _required in backends:
        if hasattr(backend, "reload_settings"):
            backend.reload_settings()
    logger.info("Configuration reloaded from %s (SIGHUP)", config_path)


def _vod_dict(task) -> dict:
    return {key: task[key] for key in task.keys()}


def process_one_vod(config: dict, vod_id: str | None = None, backends: list | None = None) -> int:
    """Process a single VOD and return 0 on success, 1 on failure."""
    db_path = config.get("database", {}).get("path", "data/kickarr.db")

    if backends is None:
        try:
            backends = create_backends(config)
        except Exception:
            logger.exception("Archive backend setup is incomplete")
            return 1

    with KickDB(db_path) as db:
        if vod_id:
            row = db.conn.execute("SELECT * FROM vods WHERE id = ?", (vod_id,)).fetchone()
            if not row:
                logger.error("VOD %s not found in database", vod_id)
                return 1
            task = row
        else:
            task = db.get_next_task()
            if not task:
                logger.info("No pending VOD tasks in the queue.")
                return 0

        vod = _vod_dict(task)
        v_id = vod["id"]
        logger.info("Selected VOD %s (%s): %s", v_id, vod.get("streamer"), vod.get("title"))

        try:
            extensions = ExtensionManager(config)
        except Exception:
            logger.exception("Archive backend setup is incomplete; leaving VOD %s pending", v_id)
            return 1

        existing_names = {row["backend"] for row in db.get_archives(v_id)}
        required_names = {backend.name for backend, required in backends if required}
        if required_names.issubset(existing_names):
            db.update_status(v_id, "completed")
            logger.info("VOD %s already has all required archive references", v_id)
            return 0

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
                    name = "%s - %s.ts" % (
                        vod.get("streamer", "Kick")[:80],
                        vod.get("title", vod["id"])[:150],
                    )
                    source = start_stream(vod["url"], config, name)
                    try:
                        if getattr(backends[0][0], "supports_segment_resume", False):
                            segments = db.get_archive_segments(v_id, backends[0][0].name)
                            result = backends[0][0].upload_stream(
                                source,
                                vod,
                                completed_segments=segments,
                                on_segment=lambda index, part: db.save_archive_segment(
                                    v_id, backends[0][0].name, index, part
                                ),
                            )
                        else:
                            result = backends[0][0].upload_stream(source, vod)
                        db.save_archive_result(v_id, result)
                    finally:
                        import asyncio
                        asyncio.run(source.close())
                except Exception:
                    if not config.get("archive", {}).get("fallback_to_disk", True):
                        raise
                    logger.exception("Direct stream failed for %s; retrying via disk", v_id)
                    db.update_status(v_id, "downloading")
                    from app.downloader import _get_or_download, _upload_file, _finish_local_file
                    file_path = _get_or_download(vod, config, db)
                    extensions.emit("after_download", vod, file_path=file_path)
                    db.update_status(v_id, "uploading")
                    _upload_file(vod, file_path, backends, db)
                    _finish_local_file(v_id, file_path, config, db)
            else:
                from app.downloader import _get_or_download, _upload_file, _finish_local_file
                db.update_status(v_id, "downloading")
                file_path = _get_or_download(vod, config, db)
                extensions.emit("after_download", vod, file_path=file_path)
                db.update_status(v_id, "uploading")
                _upload_file(vod, file_path, backends, db)
                _finish_local_file(v_id, file_path, config, db)

            extensions.emit("after_upload", vod, archives=db.get_archives(v_id))
            db.update_status(v_id, "completed")
            logger.info("VOD %s archived successfully", v_id)
            return 0
        except Exception as exc:
            logger.exception("Failed to process VOD %s", v_id)
            attempts_limit = max(1, int(config.get("archive", {}).get("max_task_attempts", 5)))
            new_status = db.record_failure(v_id, str(exc), attempts_limit)
            if new_status == "pending":
                logger.warning("VOD %s will be retried on a later queue pass", v_id)
            try:
                extensions.emit("on_error", vod, error=exc)
            except Exception:
                logger.exception("Error hook failed for VOD %s", v_id)
            return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Process one VOD from the KickArr queue, then exit")
    parser.add_argument("--vod-id", help="Specific VOD ID to process (default: oldest pending)")
    parser.add_argument("--config", default="config/config.yaml", help="Path to config.yaml")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    try:
        with open(args.config, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except (IOError, yaml.YAMLError) as e:
        logger.critical("Failed to load configuration: %s", e)
        return 1

    if not config:
        logger.critical("Configuration file is empty or invalid.")
        return 1

    # Temporarily disable active-hours gating for this one-shot run.
    config.setdefault("archive", {}).setdefault("active_hours", {})["enabled"] = False

    # Pre-create backends so SIGHUP can hot-reload their settings mid-upload.
    try:
        backends = create_backends(config)
    except Exception:
        logger.exception("Archive backend setup is incomplete")
        return 1

    signal.signal(
        signal.SIGHUP,
        lambda _signum, _frame: _reload_config(
            _signum, _frame, args.config, config, backends
        ),
    )

    return process_one_vod(config, args.vod_id, backends)


if __name__ == "__main__":
    sys.exit(main())
