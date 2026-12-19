"""Restore a previously archived VOD using its stored backend reference.

Usage: python -m app.archive.restore VOD_ID /path/to/output
"""
import argparse
import os
import sys

import yaml

from app.archive.factory import create_backends
from app.models.database import KickDB


def main() -> int:
    parser = argparse.ArgumentParser(description="Restore a VOD from a configured archive backend")
    parser.add_argument("vod_id", help="KickArr VOD ID")
    parser.add_argument("destination", help="Local output file path")
    args = parser.parse_args()

    config_path = os.environ.get("KICKARR_CONFIG", "config/config.yaml")
    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        db_path = config.get("database", {}).get("path", "data/kickarr.db")
        backends = {
            backend.name: backend
            for backend, _ in create_backends(config)
            if callable(getattr(backend, "download", None))
        }
        with KickDB(db_path) as db:
            references = db.get_archives(args.vod_id)
        # Prefer the highest-resolution archive when multiple exist.
        def _height(row: Any) -> int:
            kind = str(row["kind"] or "main")
            if kind.endswith("p"):
                try:
                    return int(kind[:-1])
                except ValueError:
                    return 0
            return 0

        reference = next(
            (row for row in sorted(references, key=_height, reverse=True)
             if row["backend"] in backends and row["remote_id"]),
            None,
        )
        if reference is None:
            raise ValueError("No restorable backend reference found for VOD %s" % args.vod_id)
        path = backends[reference["backend"]].download(reference["remote_id"], args.destination)
        print("Restored to %s" % path)
        return 0
    except Exception as exc:
        print("Restore failed: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
