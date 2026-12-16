"""Manually requeue an exhausted VOD task.

Usage: python -m app.archive.retry VOD_ID
"""
import argparse
import os
import sys

import yaml

from app.models.database import KickDB


def main() -> int:
    parser = argparse.ArgumentParser(description="Requeue a failed KickArr VOD")
    parser.add_argument("vod_id", help="KickArr VOD ID")
    args = parser.parse_args()

    config_path = os.environ.get("KICKARR_CONFIG", "config/config.yaml")
    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        db_path = config.get("database", {}).get("path", "data/kickarr.db")
        with KickDB(db_path) as db:
            if not db.requeue_failed(args.vod_id):
                raise ValueError("VOD was not found or is not currently failed")
        print("VOD %s requeued; it will be picked up on the next queue pass." % args.vod_id)
        return 0
    except Exception as exc:
        print("Could not requeue VOD: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
