import logging
from typing import List
from kickapi import KickAPI
from app.core.active_hours import within_active_hours
from app.models.database import KickDB

logger = logging.getLogger(__name__)

def sync_all(streamer_slugs: List[str], db_path: str = "data/kickarr.db", config=None) -> None:
    """Syncs VODs for a list of streamers using KickAPI."""
    if config is not None and not within_active_hours(config):
        logger.info("Outside the active archive window; skipping VOD discovery")
        return
    kick_api = KickAPI()
    
    with KickDB(db_path) as db:
        for slug in streamer_slugs:
            try:
                channel = kick_api.channel(slug)

                if channel is None or not hasattr(channel, 'id'):
                    logger.warning("Could not find streamer: %s", slug)
                    continue

                logger.info("Found %s. Syncing VODs...", slug)

                for video in channel.videos:
                    if not hasattr(video, "id"):
                        continue
                    # Prefer the stable VOD page URL (UUID-based) so yt-dlp can
                    # always resolve the current stream. KickAPI's `stream`/source
                    # HLS URLs are short-lived and expire, causing retries to fail.
                    video_url = None
                    video_uuid = getattr(video, "uuid", None)
                    if video_uuid:
                        video_url = "https://kick.com/%s/videos/%s" % (slug, video_uuid)
                    if not video_url:
                        video_url = getattr(video, "stream", None)
                    if not video_url:
                        logger.debug("Skipping VOD %s without a source URL or UUID", video.id)
                        continue

                    db.add_vod(
                        v_id=str(video.id),
                        streamer=slug,
                        title=getattr(video, "title", "Untitled VOD"),
                        url=video_url,
                    )
            except Exception as e:
                logger.critical("Critical error scanning %s: %s", slug, e)