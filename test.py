"""Send one controlled Kick VOD through the configured streaming backend.

This test bypasses the scheduler and scanner, does not save the VOD locally,
and does not add a row to the production archive database.

Usage: python test.py --url 'https://kick.com/.../videos/...'
"""
import argparse
import logging
import os
import sys
import uuid

import yaml

from app.archive.factory import create_backends
from app.downloaders.ytdlp import start_stream


def main() -> int:
    parser = argparse.ArgumentParser(description="Stream one VOD to the configured Telegram destination")
    parser.add_argument("--url", required=True, help="Kick VOD URL (use a short VOD for the first test)")
    parser.add_argument("--streamer", default="test", help="Caption label")
    parser.add_argument("--title", default="KickArr test upload", help="Caption title")
    args = parser.parse_args()

    config_path = os.environ.get("KICKARR_CONFIG", "config/config.yaml")
    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        entries = create_backends(config)
        if len(entries) != 1:
            raise ValueError("The controlled stream test requires exactly one configured backend")
        backend = entries[0][0]
        if not callable(getattr(backend, "upload_stream", None)):
            raise ValueError("Configured backend does not support direct streaming")
        vod = {
            "id": "manual-test-" + uuid.uuid4().hex[:12],
            "streamer": args.streamer,
            "title": args.title,
            "url": args.url,
        }
        filename = "%s - %s.ts" % (args.streamer, vod["id"])
        source = start_stream(args.url, config, filename)
        result = backend.upload_stream(source, vod)
        print("Upload succeeded")
        print("Telegram messages: %s" % (result.metadata or {}).get("segment_count", 1))
        if result.message_url:
            print("First message: %s" % result.message_url)
        else:
            print("Chat/message: %s / %s" % (result.chat_id, result.message_id))
        print("This test was not recorded in KickArr's VOD database.")
        return 0
    except Exception:
        logging.exception("Controlled stream test failed")
        return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main())
