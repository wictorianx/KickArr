import logging
from datetime import datetime
from typing import Dict, Any
from apscheduler.schedulers.background import BackgroundScheduler
from app.core.scanner import sync_all
from app.downloader import process_queue

logger = logging.getLogger(__name__)

def create_scheduler(config: Dict[str, Any]) -> BackgroundScheduler:
    """
    Creates and configures the background scheduler.
    
    Args:
        config: The loaded configuration dictionary.
        
    Returns:
        BackgroundScheduler: The configured scheduler instance.
    """
    scheduler = BackgroundScheduler()
    
    # Get intervals from config, defaulting to 60 mins for sync
    sync_interval = config.get('archive', {}).get('check_interval_mins', 60)

    # Sync streamers
    db_path = config.get('database', {}).get('path', 'data/kickarr.db')
    scheduler.add_job(
        sync_all,
        "interval",
        minutes=sync_interval,
        args=[config.get("streamers", []), db_path, config],
        next_run_time=datetime.now(),
    )
    
    # Process one VOD at a time; retries are naturally spaced by this interval.
    queue_interval = config.get('archive', {}).get('queue_check_interval_mins', 5)
    scheduler.add_job(
        process_queue,
        "interval",
        minutes=queue_interval,
        max_instances=1,
        args=[config],
        next_run_time=datetime.now(),
    )

    return scheduler