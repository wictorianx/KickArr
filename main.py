import yaml
import time
import logging
import os
import signal
import sys
from app.core.scheduler import create_scheduler

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


def _reload_config(config_path: str, config: dict, scheduler) -> None:
    """Reload config from disk and update scheduler jobs in place."""
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            new_config = yaml.safe_load(f)
    except (IOError, yaml.YAMLError) as e:
        logger.error("Failed to reload configuration: %s", e)
        return
    if not new_config:
        logger.error("Reloaded configuration is empty or invalid; keeping old config.")
        return

    # Mutate the existing config dict in place so scheduler job args see updates.
    config.clear()
    config.update(new_config)

    # Reschedule jobs with new intervals.
    for job in scheduler.get_jobs():
        scheduler.remove_job(job.id)

    sync_interval = config.get('archive', {}).get('check_interval_mins', 60)
    queue_interval = config.get('archive', {}).get('queue_check_interval_mins', 5)
    db_path = config.get('database', {}).get('path', 'data/kickarr.db')

    from app.core.scanner import sync_all
    from app.downloader import process_queue
    from datetime import datetime

    scheduler.add_job(
        sync_all,
        "interval",
        minutes=sync_interval,
        args=[config.get("streamers", []), db_path, config],
        next_run_time=datetime.now(),
    )
    scheduler.add_job(
        process_queue,
        "interval",
        minutes=queue_interval,
        max_instances=1,
        args=[config],
        next_run_time=datetime.now(),
    )
    logger.info("Configuration reloaded from %s", config_path)


def main() -> None:
    """Main entry point for the KickArr service."""
    try:
        config_path = os.environ.get("KICKARR_CONFIG", "config/config.yaml")
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except (IOError, yaml.YAMLError) as e:
        logger.critical("Failed to load configuration: %s", e)
        return

    if not config:
        logger.critical("Configuration file is empty or invalid.")
        return

    try:
        db_path = config.get("database", {}).get("path", "data/kickarr.db")
        from app.models.database import KickDB
        with KickDB(db_path) as db:
            recovered = db.recover_interrupted()
        if recovered:
            logger.warning("Requeued %s interrupted VOD task(s)", recovered)
    except Exception as e:
        logger.critical("Failed to initialize the archive database: %s", e)
        return

    scheduler = create_scheduler(config)

    logger.info("KickArr Service Started. Monitoring streamers...")
    scheduler.start()
    try:
        # SIGHUP reloads config without restarting the service.
        signal.signal(
            signal.SIGHUP,
            lambda _signum, _frame: _reload_config(config_path, config, scheduler),
        )
        signal.signal(signal.SIGTERM, lambda _signum, _frame: sys.exit(0))
        signal.signal(signal.SIGINT, lambda _signum, _frame: sys.exit(0))
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down service; waiting for any active VOD transfer to finish...")
        # Allow the single in-progress transfer to reach a checkpoint or fail.
        # systemd TimeoutStopSec remains the outer safety limit for hung jobs.
        scheduler.shutdown(wait=True)
        logger.info("KickArr service stopped")


if __name__ == "__main__":
    main()
